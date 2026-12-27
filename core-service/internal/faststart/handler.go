// Package faststart moves MP4 metadata to the front of a file without
// decoding it. The operation is intentionally isolated from the HTTP layer:
// ffmpeg is I/O bound and runs from the download/upload workers as well as the
// maintenance sweep without blocking request or event-loop work.
package faststart

import (
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/botnick/telegram-media-downloader/core-service/internal/hash"
)

const (
	maxBody        = 64 << 10
	defaultWorkers = 2
	maxWorkers     = 8
	maxWaiting     = 32
)

var dataTrackError = "Could not find tag for codec"

// Result statuses. Automatic callers treat skipped as a successful no-op so a
// non-MP4 container, a missing ffmpeg or a cancelled operation never blocks a
// download or upload.
const (
	StatusOptimized = "optimized"
	StatusAlready   = "already"
	StatusSkipped   = "skipped"
	StatusErrored   = "errored"
)

// Stable, non-sensitive reason codes recorded in statistics and logs.
const (
	ReasonNonMP4            = "non_mp4"
	ReasonFFmpegUnavailable = "ffmpeg_unavailable"
	ReasonCancelled         = "cancelled"
	ReasonFFmpegFailed      = "ffmpeg_failed"
	ReasonInvalidOutput     = "invalid_output"
	ReasonSizeCheck         = "size_check"
	ReasonSourceChanged     = "source_changed"
	ReasonCommitFailed      = "commit_failed"
	ReasonIOError           = "io_error"
)

// ErrNotMP4 marks a file that is not a valid MP4-family container. Its text is
// kept compatible with the error returned by the original HTTP handler.
var ErrNotMP4 = errors.New("ffmpeg: input is not a valid MP4 container")

// ErrFFmpegUnavailable marks a missing or non-executable ffmpeg binary.
var ErrFFmpegUnavailable = errors.New("ffmpeg: executable not found")

type request struct {
	Path   string `json:"path"`
	FFmpeg string `json:"ffmpeg,omitempty"`
}

type response struct {
	Status  string `json:"status"`
	NewSize int64  `json:"newSize,omitempty"`
	Reason  string `json:"reason,omitempty"`
}

// Result describes one faststart attempt and never contains a path or file
// name, so callers can persist/log it safely.
type Result struct {
	Status  string `json:"status"`
	NewSize int64  `json:"newSize,omitempty"`
	Reason  string `json:"reason,omitempty"`
	SHA256  string `json:"-"`
}

// Options configures an automatic faststart rewrite. OnCommit runs after the
// optimized bytes replace the source but before the rollback backup is
// discarded; if it fails, the original file is restored atomically.
type Options struct {
	FFmpeg   string
	OnCommit func(ctx context.Context, path string, newSize int64, sha256Hex string) error
}

// Handler serves POST /v1/faststart.
type Handler struct {
	Roots *hash.Roots
	Log   *slog.Logger

	Workers int
	once    sync.Once
	slots   chan struct{}
	waiting chan struct{}
}

func (h *Handler) init() {
	h.once.Do(func() {
		workers := h.Workers
		if workers < 1 {
			workers = defaultWorkers
			if raw := strings.TrimSpace(os.Getenv("FASTSTART_CONCURRENCY")); raw != "" {
				if n, err := strconv.Atoi(raw); err == nil && n > 0 {
					workers = n
				}
			}
		}
		if workers > maxWorkers {
			workers = maxWorkers
		}
		h.slots = make(chan struct{}, workers)
		h.waiting = make(chan struct{}, maxWaiting)
	})
}

func (h *Handler) acquire(ctx context.Context) error {
	h.init()
	select {
	case h.slots <- struct{}{}:
		return nil
	default:
	}
	select {
	case h.waiting <- struct{}{}:
	case <-ctx.Done():
		return ctx.Err()
	default:
		return errors.New("faststart queue is full")
	}
	defer func() { <-h.waiting }()
	select {
	case h.slots <- struct{}{}:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (h *Handler) release() { <-h.slots }

// Concurrency returns the bounded worker count configured by Workers or
// FASTSTART_CONCURRENCY, matching the HTTP handler.
func Concurrency() int {
	workers := defaultWorkers
	if raw := strings.TrimSpace(os.Getenv("FASTSTART_CONCURRENCY")); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil && n > 0 {
			workers = n
		}
	}
	if workers > maxWorkers {
		workers = maxWorkers
	}
	if workers < 1 {
		workers = 1
	}
	return workers
}

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	var req request
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBody))
	if err := dec.Decode(&req); err != nil || req.Path == "" {
		writeError(w, http.StatusBadRequest, "EINVAL", `body must be JSON {"path":"/abs/file"}`)
		return
	}
	resolved, err := h.Roots.Resolve(req.Path)
	if err != nil {
		h.writeResolveError(w, err)
		return
	}
	st, err := os.Stat(resolved)
	if err != nil {
		writeFileError(w, err)
		return
	}
	if !st.Mode().IsRegular() {
		writeError(w, http.StatusUnprocessableEntity, "EISDIR", "faststart input is not a regular file")
		return
	}

	if err := h.acquire(r.Context()); err != nil {
		if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
			writeError(w, 499, "ECANCELED", err.Error())
		} else {
			writeError(w, http.StatusServiceUnavailable, "EQUEUEFULL", err.Error())
		}
		return
	}
	defer h.release()

	result, err := Optimize(r.Context(), resolved, Options{FFmpeg: req.FFmpeg})
	if err != nil {
		code := "EIO"
		if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
			code = "ECANCELED"
		} else if strings.HasPrefix(err.Error(), "ffmpeg:") {
			code = "EFFMPEG"
		}
		if h.Log != nil && code != "ECANCELED" {
			h.Log.Debug("faststart failed", "code", code, "reason", result.Reason)
		}
		writeError(w, hash.StatusFor(code), code, err.Error())
		return
	}
	hash.WriteJSON(w, http.StatusOK, response{Status: result.Status, NewSize: result.NewSize, Reason: result.Reason})
}

// ResolveFFmpeg locates the ffmpeg binary without exposing its path in errors.
func ResolveFFmpeg(requested string) (string, error) {
	bin := strings.TrimSpace(requested)
	if bin == "" {
		bin = strings.TrimSpace(os.Getenv("FFMPEG_PATH"))
	}
	if bin == "" {
		found, err := exec.LookPath("ffmpeg")
		if err != nil {
			return "", ErrFFmpegUnavailable
		}
		return found, nil
	}
	found, err := exec.LookPath(bin)
	if err != nil {
		return "", ErrFFmpegUnavailable
	}
	return found, nil
}

// FFmpegAvailable reports whether the configured ffmpeg executable can be run.
func FFmpegAvailable() bool {
	_, err := ResolveFFmpeg("")
	return err == nil
}

// Optimize rewrites an MP4-family file with moov at the front. It serializes
// concurrent calls for the same path, writes to a unique temporary sibling,
// validates the output, preserves the original on any failure, and calls
// Options.OnCommit before discarding the rollback backup.
func Optimize(ctx context.Context, path string, opts Options) (Result, error) {
	if err := ctx.Err(); err != nil {
		return Result{Status: StatusSkipped, Reason: ReasonCancelled}, err
	}
	release, err := acquirePathLock(ctx, path)
	if err != nil {
		return Result{Status: StatusSkipped, Reason: ReasonCancelled}, err
	}
	defer release()
	return optimizeLocked(ctx, path, opts)
}

func optimizeLocked(ctx context.Context, path string, opts Options) (Result, error) {
	if err := ctx.Err(); err != nil {
		return Result{Status: StatusSkipped, Reason: ReasonCancelled}, err
	}
	srcStat, err := os.Stat(path)
	if err != nil {
		return Result{Status: StatusErrored, Reason: ReasonIOError}, err
	}
	if !srcStat.Mode().IsRegular() {
		return Result{Status: StatusErrored, Reason: ReasonIOError}, errors.New("faststart input is not a regular file")
	}
	atom, err := secondAtom(path)
	if err != nil {
		if errors.Is(err, ErrNotMP4) {
			return Result{Status: StatusSkipped, Reason: ReasonNonMP4}, err
		}
		return Result{Status: StatusErrored, Reason: ReasonIOError}, err
	}
	if atom == "moov" {
		return Result{Status: StatusAlready}, nil
	}
	if atom == "" {
		return Result{Status: StatusSkipped, Reason: ReasonNonMP4}, ErrNotMP4
	}
	bin, err := ResolveFFmpeg(opts.FFmpeg)
	if err != nil {
		return Result{Status: StatusSkipped, Reason: ReasonFFmpegUnavailable}, err
	}
	if err := ctx.Err(); err != nil {
		return Result{Status: StatusSkipped, Reason: ReasonCancelled}, err
	}

	tmpFile, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+".faststart-*.tmp")
	if err != nil {
		return Result{Status: StatusErrored, Reason: ReasonIOError}, err
	}
	tmp := tmpFile.Name()
	if err := tmpFile.Close(); err != nil {
		_ = os.Remove(tmp)
		return Result{Status: StatusErrored, Reason: ReasonIOError}, err
	}
	defer func() { _ = os.Remove(tmp) }()

	args := func(dropData bool) []string {
		out := []string{"-hide_banner", "-loglevel", "error", "-i", path, "-c", "copy", "-map", "0"}
		if dropData {
			out = append(out, "-map", "-0:d")
		}
		return append(out, "-movflags", "+faststart", "-f", "mp4", "-y", tmp)
	}
	if err := runFFmpeg(ctx, bin, args(false)); err != nil {
		if ctx.Err() != nil {
			return Result{Status: StatusSkipped, Reason: ReasonCancelled}, ctx.Err()
		}
		if !strings.Contains(err.Error(), dataTrackError) {
			return Result{Status: StatusErrored, Reason: ReasonFFmpegFailed}, err
		}
		if err = runFFmpeg(ctx, bin, args(true)); err != nil {
			if ctx.Err() != nil {
				return Result{Status: StatusSkipped, Reason: ReasonCancelled}, ctx.Err()
			}
			return Result{Status: StatusErrored, Reason: ReasonFFmpegFailed}, err
		}
	}
	if err := ctx.Err(); err != nil {
		return Result{Status: StatusSkipped, Reason: ReasonCancelled}, err
	}
	tmpStat, err := os.Stat(tmp)
	if err != nil || !tmpStat.Mode().IsRegular() {
		if err == nil {
			err = os.ErrNotExist
		}
		return Result{Status: StatusErrored, Reason: ReasonInvalidOutput}, fmt.Errorf("ffmpeg: produced no output: %w", err)
	}
	if tmpStat.Size() <= 0 {
		return Result{Status: StatusErrored, Reason: ReasonInvalidOutput}, errors.New("ffmpeg: produced empty output")
	}
	outAtom, err := secondAtom(tmp)
	if err != nil || outAtom != "moov" {
		return Result{Status: StatusErrored, Reason: ReasonInvalidOutput}, errors.New("ffmpeg: output is not a faststart-ready MP4 container")
	}
	srcNow, err := os.Stat(path)
	if err != nil || !sameSource(srcStat, srcNow) {
		return Result{Status: StatusErrored, Reason: ReasonSourceChanged}, errors.New("source file changed during faststart")
	}
	if tmpStat.Size() < int64(float64(srcStat.Size())*0.8) || tmpStat.Size() > int64(float64(srcStat.Size())*1.1) {
		return Result{Status: StatusErrored, Reason: ReasonSizeCheck}, fmt.Errorf("ffmpeg: output size sanity check failed: src=%d tmp=%d", srcStat.Size(), tmpStat.Size())
	}
	if err := os.Chmod(tmp, srcStat.Mode().Perm()); err != nil {
		return Result{Status: StatusErrored, Reason: ReasonIOError}, err
	}
	sum, err := hashFile(ctx, tmp)
	if err != nil {
		if ctx.Err() != nil {
			return Result{Status: StatusSkipped, Reason: ReasonCancelled}, ctx.Err()
		}
		return Result{Status: StatusErrored, Reason: ReasonIOError}, err
	}
	if err := syncFile(tmp); err != nil {
		return Result{Status: StatusErrored, Reason: ReasonIOError}, err
	}
	if err := ctx.Err(); err != nil {
		return Result{Status: StatusSkipped, Reason: ReasonCancelled}, err
	}

	backup, err := uniqueSibling(path, ".faststart-backup-")
	if err != nil {
		return Result{Status: StatusErrored, Reason: ReasonIOError}, err
	}
	linked := os.Link(path, backup) == nil
	if !linked {
		if err := copyFile(path, backup, srcStat.Mode().Perm()); err != nil {
			_ = os.Remove(backup)
			return Result{Status: StatusErrored, Reason: ReasonIOError}, err
		}
	}
	if err := renameWithRetry(ctx, tmp, path); err != nil {
		_ = os.Remove(backup)
		if ctx.Err() != nil {
			return Result{Status: StatusSkipped, Reason: ReasonCancelled}, ctx.Err()
		}
		return Result{Status: StatusErrored, Reason: ReasonIOError}, err
	}

	if opts.OnCommit != nil {
		if commitErr := opts.OnCommit(ctx, path, tmpStat.Size(), sum); commitErr != nil {
			restoreErr := renameWithRetry(context.WithoutCancel(ctx), backup, path)
			if restoreErr != nil {
				// Keep the backup for manual recovery rather than deleting the
				// only remaining copy of the original bytes.
				return Result{Status: StatusErrored, Reason: ReasonCommitFailed}, errors.Join(commitErr, fmt.Errorf("restore original media: %w", restoreErr))
			}
			_ = os.Remove(backup)
			if ctx.Err() != nil {
				return Result{Status: StatusSkipped, Reason: ReasonCancelled}, ctx.Err()
			}
			return Result{Status: StatusErrored, Reason: ReasonCommitFailed}, commitErr
		}
	}
	_ = os.Remove(backup)
	return Result{Status: StatusOptimized, NewSize: tmpStat.Size(), SHA256: sum}, nil
}

func sameSource(before, after os.FileInfo) bool {
	return before != nil && after != nil && os.SameFile(before, after) &&
		before.Size() == after.Size() && before.ModTime().Equal(after.ModTime())
}

func hashFile(ctx context.Context, path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	buf := make([]byte, 1<<20)
	for {
		if err := ctx.Err(); err != nil {
			return "", err
		}
		n, readErr := f.Read(buf)
		if n > 0 {
			_, _ = h.Write(buf[:n])
		}
		if readErr != nil {
			if errors.Is(readErr, io.EOF) {
				break
			}
			return "", readErr
		}
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func syncFile(path string) error {
	f, err := os.OpenFile(path, os.O_RDWR, 0)
	if err != nil {
		return err
	}
	return errors.Join(f.Sync(), f.Close())
}

func uniqueSibling(path, prefix string) (string, error) {
	f, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+prefix+"*")
	if err != nil {
		return "", err
	}
	name := f.Name()
	if err := f.Close(); err != nil {
		_ = os.Remove(name)
		return "", err
	}
	if err := os.Remove(name); err != nil {
		return "", err
	}
	return name, nil
}

func copyFile(from, to string, mode os.FileMode) error {
	in, err := os.Open(from)
	if err != nil {
		return err
	}
	out, err := os.OpenFile(to, os.O_CREATE|os.O_EXCL|os.O_WRONLY, mode)
	if err != nil {
		_ = in.Close()
		return err
	}
	_, copyErr := io.Copy(out, in)
	closeErr := errors.Join(out.Close(), in.Close())
	if copyErr != nil || closeErr != nil {
		_ = os.Remove(to)
		return errors.Join(copyErr, closeErr)
	}
	return nil
}

// pathLocks serializes rewrites of one physical path without blocking other
// files. Reference counts let idle entries disappear after the last waiter.
var pathLocks = struct {
	sync.Mutex
	entries map[string]*pathLockEntry
}{entries: map[string]*pathLockEntry{}}

type pathLockEntry struct {
	ch   chan struct{}
	refs int
}

func acquirePathLock(ctx context.Context, path string) (func(), error) {
	key := filepath.Clean(path)
	if abs, err := filepath.Abs(key); err == nil {
		key = abs
	}
	pathLocks.Lock()
	entry := pathLocks.entries[key]
	if entry == nil {
		entry = &pathLockEntry{ch: make(chan struct{}, 1)}
		pathLocks.entries[key] = entry
	}
	entry.refs++
	pathLocks.Unlock()

	drop := func() {
		pathLocks.Lock()
		entry.refs--
		if entry.refs == 0 {
			delete(pathLocks.entries, key)
		}
		pathLocks.Unlock()
	}
	select {
	case entry.ch <- struct{}{}:
		return func() {
			<-entry.ch
			drop()
		}, nil
	case <-ctx.Done():
		drop()
		return nil, ctx.Err()
	}
}

func secondAtom(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	head := make([]byte, 64)
	n, err := io.ReadFull(f, head)
	if err != nil && n < 16 {
		return "", ErrNotMP4
	}
	if string(head[4:8]) != "ftyp" {
		return "", ErrNotMP4
	}
	sz := binary.BigEndian.Uint32(head[:4])
	if sz < 8 || sz > 1024 {
		return "", fmt.Errorf("%w: invalid ftyp atom", ErrNotMP4)
	}
	if int(sz)+8 > n {
		buf := make([]byte, 8)
		if _, err := f.ReadAt(buf, int64(sz)); err != nil {
			return "", fmt.Errorf("%w: input is truncated", ErrNotMP4)
		}
		return string(buf[4:8]), nil
	}
	return string(head[sz+4 : sz+8]), nil
}

func runFFmpeg(ctx context.Context, bin string, args []string) error {
	cmd := exec.CommandContext(ctx, bin, args...)
	var stderr limitedBuffer
	cmd.Stderr = &stderr
	if err := cmd.Run(); err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		msg := strings.TrimSpace(stderr.String())
		if msg == "" {
			msg = err.Error()
		}
		return fmt.Errorf("ffmpeg: %s", msg[:min(len(msg), 400)])
	}
	return nil
}

type limitedBuffer struct{ b []byte }

func (b *limitedBuffer) Write(p []byte) (int, error) {
	if len(b.b) < 4096 {
		n := min(4096-len(b.b), len(p))
		b.b = append(b.b, p[:n]...)
	}
	return len(p), nil
}
func (b *limitedBuffer) String() string { return string(b.b) }

func renameWithRetry(ctx context.Context, from, to string) error {
	var last error
	for i := 0; i < 6; i++ {
		if err := os.Rename(from, to); err == nil {
			return nil
		} else {
			last = err
			if !errors.Is(err, os.ErrPermission) && !errors.Is(err, os.ErrExist) {
				return err
			}
		}
		t := time.NewTimer(time.Duration(200*(1<<i)) * time.Millisecond)
		select {
		case <-ctx.Done():
			t.Stop()
			return ctx.Err()
		case <-t.C:
		}
	}
	// Unix rename is atomic; on Windows an open reader can keep the target
	// locked. Copying then removing is the same last-resort behavior used by
	// the earlier implementation.
	in, err := os.Open(from)
	if err != nil {
		return last
	}
	out, err := os.Create(to)
	if err != nil {
		_ = in.Close()
		return last
	}
	_, copyErr := io.Copy(out, in)
	closeErr := errors.Join(out.Close(), in.Close())
	if copyErr != nil || closeErr != nil {
		return errors.Join(copyErr, closeErr)
	}
	return os.Remove(from)
}

func (h *Handler) writeResolveError(w http.ResponseWriter, err error) {
	code := "EIO"
	var he *hash.Error
	if errors.As(err, &he) {
		code = he.Code
	}
	writeError(w, hash.StatusFor(code), code, err.Error())
}

func writeFileError(w http.ResponseWriter, err error) {
	code := "EIO"
	if errors.Is(err, os.ErrNotExist) {
		code = "ENOENT"
	}
	writeError(w, hash.StatusFor(code), code, err.Error())
}

func writeError(w http.ResponseWriter, status int, code, msg string) {
	hash.WriteError(w, status, code, msg)
}

func min(a, b int) int {
	if a < b {
		return a
	}
	return b
}
