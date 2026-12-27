package app

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/botnick/telegram-media-downloader/core-service/internal/faststart"
	"github.com/botnick/telegram-media-downloader/core-service/internal/ws"
)

const (
	faststartAutoStatsKey      = "faststart_auto_stats"
	faststartAutoReasonMissing = "missing"
)

type faststartAutoCacheEntry struct {
	result faststart.Result
	at     time.Time
}

// faststartAutoStats is the persisted, non-sensitive summary of automatic
// post-download faststart decisions shown by the maintenance page.
type faststartAutoStats struct {
	Total           int64   `json:"total"`
	Optimized       int64   `json:"optimized"`
	Already         int64   `json:"already"`
	Skipped         int64   `json:"skipped"`
	Errored         int64   `json:"errored"`
	LastAt          *int64  `json:"lastAt"`
	LastResult      *string `json:"lastResult"`
	LastError       *string `json:"lastError"`
	FFmpegAvailable bool    `json:"ffmpegAvailable"`
}

type faststartAutoStatsResponse struct {
	Success bool `json:"success"`
	faststartAutoStats
}

func defaultFaststartAutoStats() faststartAutoStats {
	return faststartAutoStats{FFmpegAvailable: faststart.FFmpegAvailable()}
}

func (a *App) loadFaststartAutoStats(ctx context.Context) faststartAutoStats {
	stats := defaultFaststartAutoStats()
	if a.db == nil || a.db.Reader == nil {
		return stats
	}
	var raw string
	if err := a.db.Reader.QueryRowContext(ctx, `SELECT value FROM kv WHERE key=?`, faststartAutoStatsKey).Scan(&raw); err != nil {
		return stats
	}
	_ = json.Unmarshal([]byte(raw), &stats)
	return stats
}

func (a *App) recordFaststartAuto(ctx context.Context, result faststart.Result) {
	status := result.Status
	if status == "" {
		status = faststart.StatusErrored
		result.Reason = faststart.ReasonIOError
	}
	now := time.Now().UnixMilli()
	lastResult := status
	var lastError *string
	if status == faststart.StatusErrored {
		reason := result.Reason
		if reason == "" {
			reason = faststart.ReasonIOError
		}
		lastError = &reason
	}

	a.faststartMu.Lock()
	stats := a.loadFaststartAutoStats(context.WithoutCancel(ctx))
	stats.Total++
	switch status {
	case faststart.StatusOptimized:
		stats.Optimized++
	case faststart.StatusAlready:
		stats.Already++
	case faststart.StatusSkipped:
		stats.Skipped++
	case faststart.StatusErrored:
		stats.Errored++
	default:
		stats.Errored++
		lastResult = faststart.StatusErrored
	}
	stats.LastAt = &now
	stats.LastResult = &lastResult
	stats.LastError = lastError
	if result.Reason == faststart.ReasonFFmpegUnavailable {
		stats.FFmpegAvailable = false
	} else if status == faststart.StatusOptimized || status == faststart.StatusAlready {
		stats.FFmpegAvailable = true
	} else {
		stats.FFmpegAvailable = faststart.FFmpegAvailable()
	}
	if raw, err := json.Marshal(stats); err == nil && a.db != nil && a.db.Writer != nil {
		_, _ = a.db.Writer.ExecContext(context.WithoutCancel(ctx),
			`INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at`,
			faststartAutoStatsKey, string(raw), now)
	}
	a.faststartMu.Unlock()

	payload := map[string]any{"result": status}
	if status == faststart.StatusErrored {
		reason := result.Reason
		if reason == "" {
			reason = faststart.ReasonIOError
		}
		payload["error"] = reason
	} else if status == faststart.StatusSkipped && result.Reason != "" {
		payload["error"] = result.Reason
	}
	if a.hub != nil {
		a.hub.Broadcast(ws.Event{Type: "faststart_auto_done", Flat: true, Payload: payload})
	}
}

// autoFaststartVideo runs the faststart rewrite for a catalogued video file
// before thumbnails or an upload can observe it. Every failure degrades to a
// safe result so callers continue with the original bytes.
func (a *App) autoFaststartVideo(ctx context.Context, storedPath, fileType string) faststart.Result {
	if ctx == nil {
		ctx = context.Background()
	}
	storedPath = strings.ReplaceAll(strings.TrimSpace(storedPath), "\\", "/")
	result := faststart.Result{Status: faststart.StatusSkipped, Reason: faststartAutoReasonMissing}
	if storedPath == "" {
		return result
	}
	normalized := filepath.ToSlash(storedPath)
	if fileType == "" {
		var storedType sql.NullString
		err := a.db.Reader.QueryRowContext(ctx,
			`SELECT file_type FROM downloads WHERE status='completed' AND (file_path=? OR REPLACE(file_path,char(92),'/')=?) LIMIT 1`,
			normalized, normalized).Scan(&storedType)
		if err != nil {
			return result
		}
		fileType = storedType.String
	}
	if fileType != "video" {
		return faststart.Result{Status: faststart.StatusSkipped, Reason: faststart.ReasonNonMP4}
	}

	resolved, err := a.seekbarSource(normalized)
	if err != nil {
		result = faststart.Result{Status: faststart.StatusSkipped, Reason: faststartAutoReasonMissing}
		a.recordFaststartAuto(ctx, result)
		a.logf("[faststart] auto %s (%s)", result.Status, result.Reason)
		return result
	}
	cacheKey := faststartAutoKey(resolved)
	if cached, ok := a.cachedFaststartAuto(cacheKey); ok {
		return cached
	}

	a.faststartMu.Lock()
	if a.faststartAutoSlots == nil {
		a.faststartAutoSlots = make(chan struct{}, faststart.Concurrency())
	}
	slots := a.faststartAutoSlots
	a.faststartMu.Unlock()
	select {
	case slots <- struct{}{}:
		defer func() { <-slots }()
	case <-ctx.Done():
		result = faststart.Result{Status: faststart.StatusSkipped, Reason: faststart.ReasonCancelled}
		a.recordFaststartAuto(ctx, result)
		a.logf("[faststart] auto %s (%s)", result.Status, result.Reason)
		return result
	}
	if cached, ok := a.cachedFaststartAuto(cacheKey); ok {
		return cached
	}

	opts := faststart.Options{
		OnCommit: func(commitCtx context.Context, _ string, newSize int64, sha256Hex string) error {
			if a.library == nil {
				return errors.New("media library unavailable")
			}
			return a.library.UpdateOptimizedMedia(commitCtx, normalized, newSize, sha256Hex)
		},
	}
	result, err = faststart.Optimize(ctx, resolved, opts)
	if result.Status == "" {
		result = faststart.Result{Status: faststart.StatusErrored, Reason: faststart.ReasonIOError}
		if err != nil && (errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded)) {
			result = faststart.Result{Status: faststart.StatusSkipped, Reason: faststart.ReasonCancelled}
		}
	}
	if result.Reason == "" && result.Status == faststart.StatusErrored {
		result.Reason = faststart.ReasonIOError
	}
	if cacheableFaststartAuto(result) {
		currentKey := faststartAutoKey(resolved)
		a.cacheFaststartAuto(currentKey, result)
		if cacheKey != "" && cacheKey != currentKey {
			a.cacheFaststartAuto(cacheKey, result)
		}
	}
	a.recordFaststartAuto(ctx, result)
	if result.Reason != "" {
		a.logf("[faststart] auto %s (%s)", result.Status, result.Reason)
	} else {
		a.logf("[faststart] auto %s", result.Status)
	}
	return result
}

func faststartAutoKey(path string) string {
	info, err := os.Stat(path)
	if err != nil {
		return ""
	}
	return fmt.Sprintf("%s|%d|%d", filepath.Clean(path), info.Size(), info.ModTime().UnixNano())
}

func (a *App) cachedFaststartAuto(key string) (faststart.Result, bool) {
	if key == "" {
		return faststart.Result{}, false
	}
	a.faststartMu.Lock()
	defer a.faststartMu.Unlock()
	entry, ok := a.faststartAutoCache[key]
	if !ok || time.Since(entry.at) > time.Hour {
		return faststart.Result{}, false
	}
	return entry.result, true
}

func (a *App) cacheFaststartAuto(key string, result faststart.Result) {
	if key == "" {
		return
	}
	a.faststartMu.Lock()
	defer a.faststartMu.Unlock()
	if a.faststartAutoCache == nil {
		a.faststartAutoCache = make(map[string]faststartAutoCacheEntry)
	}
	now := time.Now()
	if len(a.faststartAutoCache) > 2048 {
		for k, entry := range a.faststartAutoCache {
			if now.Sub(entry.at) > time.Hour {
				delete(a.faststartAutoCache, k)
			}
		}
		if len(a.faststartAutoCache) > 2048 {
			clear(a.faststartAutoCache)
		}
	}
	a.faststartAutoCache[key] = faststartAutoCacheEntry{result: result, at: now}
}

func cacheableFaststartAuto(result faststart.Result) bool {
	if result.Status != faststart.StatusSkipped {
		return true
	}
	switch result.Reason {
	case faststart.ReasonCancelled, faststart.ReasonFFmpegUnavailable, faststartAutoReasonMissing:
		return false
	}
	return true
}
