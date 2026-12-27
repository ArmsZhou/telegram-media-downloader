package app

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/botnick/telegram-media-downloader/core-service/internal/telegram"
	"github.com/gorilla/websocket"
	"github.com/gotd/td/tg"
)

const appMoovCopyScript = "#!/bin/sh\nout=\"\"\nfor arg; do out=\"$arg\"; done\ncp \"$5\" \"$out\"\nprintf 'moov' | dd of=\"$out\" bs=1 seek=20 conv=notrunc 2>/dev/null\nprintf 'xx' >> \"$out\"\n"

func testFaststartMP4(atom string) []byte {
	b := make([]byte, 24)
	binary.BigEndian.PutUint32(b[:4], 16)
	copy(b[4:8], "ftyp")
	copy(b[16:20], atom)
	binary.BigEndian.PutUint32(b[16:20], 8)
	copy(b[20:24], atom)
	return b
}

func testFaststartSum(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

func testFaststartFFmpeg(t *testing.T, body string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "ffmpeg")
	if err := os.WriteFile(path, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FFMPEG_PATH", path)
}

func testVideoMessage(id int, channel, doc int64, size int64, text string) *tg.Message {
	return &tg.Message{
		ID:      id,
		Message: text,
		PeerID:  &tg.PeerChannel{ChannelID: channel},
		Media: &tg.MessageMediaDocument{Document: &tg.Document{
			ID:       doc,
			Size:     size,
			DCID:     2,
			MimeType: "video/mp4",
			Attributes: []tg.DocumentAttributeClass{
				&tg.DocumentAttributeFilename{FileName: "clip.mp4"},
			},
		}},
	}
}

func testFaststartTransport(data []byte) mediaTransport {
	return mediaTransport(func(_ context.Context, _ telegram.Attachment, w io.Writer) error {
		_, err := w.Write(data)
		return err
	})
}

func testFaststartApp(t *testing.T, output io.Writer) *App {
	t.Helper()
	ctx := context.Background()
	if output == nil {
		output = io.Discard
	}
	a, err := newConfiguredTestApp(ctx, Config{DataDir: t.TempDir(), Output: output})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { a.Close() })
	return a
}

func testAutoStats(t *testing.T, a *App) map[string]any {
	t.Helper()
	token, err := a.sessions.Create(context.Background(), "admin")
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodGet, "/api/maintenance/faststart/auto-stats", nil)
	req.AddCookie(&http.Cookie{Name: a.sessions.CookieName(), Value: token})
	rec := httptest.NewRecorder()
	a.Handler().ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("auto stats status=%d body=%s", rec.Code, rec.Body.String())
	}
	var out map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	return out
}

func testInsertDownload(t *testing.T, a *App, id int64, group string, message int, name, relPath string, data []byte) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(filepath.Join(a.downloadsDir, filepath.FromSlash(relPath))), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(a.downloadsDir, filepath.FromSlash(relPath)), data, 0o600); err != nil {
		t.Fatal(err)
	}
	_, err := a.db.Writer.Exec(`INSERT INTO downloads(id,group_id,group_name,message_id,file_name,file_size,file_type,file_path,file_hash,telegram_media_size,status)
		VALUES(?,?,?,?,?,?,?,?,?,?,'completed')`, id, group, "Source", message, name, len(data), "video", relPath, testFaststartSum(data), len(data))
	if err != nil {
		t.Fatal(err)
	}
}

func TestIngestVideoFaststartUpdatesMetadataAndStats(t *testing.T) {
	a := testFaststartApp(t, nil)
	testFaststartFFmpeg(t, appMoovCopyScript)
	original := testFaststartMP4("mdat")
	record, err := a.IngestTelegram(context.Background(), testVideoMessage(10, 123, 1001, int64(len(original)), ""), "Source", testFaststartTransport(original))
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(a.downloadsDir, filepath.FromSlash(record.Path))
	optimized, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(optimized) != 26 || string(optimized[20:24]) != "moov" {
		t.Fatalf("optimized size=%d atom=%q", len(optimized), optimized[20:24])
	}
	optHash := testFaststartSum(optimized)
	if record.SHA256 != optHash {
		t.Fatalf("record sha=%q want %q", record.SHA256, optHash)
	}
	var size, telegramSize int64
	var fileHash string
	var sourceHash *string
	if err := a.db.Reader.QueryRow(`SELECT file_size,file_hash,source_hash,telegram_media_size FROM downloads WHERE id=?`, record.ID).Scan(&size, &fileHash, &sourceHash, &telegramSize); err != nil {
		t.Fatal(err)
	}
	if size != 26 || fileHash != optHash || telegramSize != int64(len(original)) {
		t.Fatalf("size=%d hash=%q telegram=%d", size, fileHash, telegramSize)
	}
	if sourceHash == nil || *sourceHash != testFaststartSum(original) {
		t.Fatalf("source_hash=%v want %q", sourceHash, testFaststartSum(original))
	}
	var verifiedSize int64
	var verifiedHash, fingerprint string
	if err := a.db.Reader.QueryRow(`SELECT size,sha256,fingerprint FROM tgdl_verified_media WHERE path=?`, record.Path).Scan(&verifiedSize, &verifiedHash, &fingerprint); err != nil {
		t.Fatal(err)
	}
	if verifiedSize != 26 || verifiedHash != optHash || fingerprint == "" {
		t.Fatalf("verified size=%d hash=%q fingerprint=%q", verifiedSize, verifiedHash, fingerprint)
	}
	stats := testAutoStats(t, a)
	if stats["total"] != float64(1) || stats["optimized"] != float64(1) || stats["already"] != float64(0) || stats["skipped"] != float64(0) || stats["errored"] != float64(0) || stats["lastResult"] != "optimized" || stats["lastError"] != nil || stats["ffmpegAvailable"] != true {
		t.Fatalf("auto stats=%#v", stats)
	}
	var raw string
	if err := a.db.Reader.QueryRow(`SELECT value FROM kv WHERE key=?`, faststartAutoStatsKey).Scan(&raw); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(raw, "clip.mp4") || strings.Contains(raw, a.downloadsDir) {
		t.Fatalf("persisted stats leaked path: %s", raw)
	}
}

func TestFaststartRefreshUpdatesAllRowsSharingPath(t *testing.T) {
	a := testFaststartApp(t, nil)
	testFaststartFFmpeg(t, appMoovCopyScript)
	original := testFaststartMP4("mdat")
	rel := "videos/shared.mp4"
	path := filepath.Join(a.downloadsDir, filepath.FromSlash(rel))
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, original, 0o600); err != nil {
		t.Fatal(err)
	}
	origSum := testFaststartSum(original)
	if _, err := a.db.Writer.Exec(`INSERT INTO downloads(id,group_id,group_name,message_id,file_name,file_size,file_type,file_path,file_hash,source_hash,telegram_media_size,status) VALUES
		(901,'-1000000000123','Source',1,'a.mp4',?, 'video',?,?,NULL,999,'completed'),
		(902,'-1000000000456','Other',2,'a.mp4',?, 'video',?,?,'original-telegram-hash',888,'completed')`, len(original), rel, origSum, len(original), rel, origSum); err != nil {
		t.Fatal(err)
	}
	if _, err := a.db.Writer.Exec(`INSERT INTO tgdl_verified_media(path,size,mtime_ns,sha256,fingerprint) VALUES(?,?,?,?,?)`, rel, len(original), 1, origSum, "old-fingerprint"); err != nil {
		t.Fatal(err)
	}
	result := a.autoFaststartVideo(context.Background(), rel, "video")
	if result.Status != "optimized" {
		t.Fatalf("result=%+v", result)
	}
	optimized, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	optSum := testFaststartSum(optimized)
	for _, tc := range []struct {
		id         int64
		telegram   int64
		sourceHash string
	}{
		{901, 999, origSum},
		{902, 888, "original-telegram-hash"},
	} {
		var size, telegram int64
		var fileHash, sourceHash string
		if err := a.db.Reader.QueryRow(`SELECT file_size,file_hash,source_hash,telegram_media_size FROM downloads WHERE id=?`, tc.id).Scan(&size, &fileHash, &sourceHash, &telegram); err != nil {
			t.Fatal(err)
		}
		if size != int64(len(optimized)) || fileHash != optSum || sourceHash != tc.sourceHash || telegram != tc.telegram {
			t.Fatalf("row %d size=%d hash=%q source=%q telegram=%d", tc.id, size, fileHash, sourceHash, telegram)
		}
	}
	var verifiedSize int64
	var verifiedHash, fingerprint string
	if err := a.db.Reader.QueryRow(`SELECT size,sha256,fingerprint FROM tgdl_verified_media WHERE path=?`, rel).Scan(&verifiedSize, &verifiedHash, &fingerprint); err != nil {
		t.Fatal(err)
	}
	if verifiedSize != int64(len(optimized)) || verifiedHash != optSum || fingerprint == "" || fingerprint == "old-fingerprint" {
		t.Fatalf("verified size=%d hash=%q fp=%q", verifiedSize, verifiedHash, fingerprint)
	}
}

func TestIngestVideoFaststartFailureDegradesSafely(t *testing.T) {
	var logs bytes.Buffer
	a := testFaststartApp(t, &logs)
	testFaststartFFmpeg(t, "#!/bin/sh\necho 'failed reading secret-clip.mp4 in /private/path' >&2\nexit 1\n")
	original := testFaststartMP4("mdat")
	record, err := a.IngestTelegram(context.Background(), testVideoMessage(11, 123, 1002, int64(len(original)), ""), "Source", testFaststartTransport(original))
	if err != nil {
		t.Fatal(err)
	}
	got, err := os.ReadFile(filepath.Join(a.downloadsDir, filepath.FromSlash(record.Path)))
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, original) {
		t.Fatal("failed faststart changed original bytes")
	}
	var size int64
	var fileHash string
	var sourceHash *string
	if err := a.db.Reader.QueryRow(`SELECT file_size,file_hash,source_hash FROM downloads WHERE id=?`, record.ID).Scan(&size, &fileHash, &sourceHash); err != nil {
		t.Fatal(err)
	}
	if size != int64(len(original)) || fileHash != testFaststartSum(original) || sourceHash != nil {
		t.Fatalf("metadata changed on failure: size=%d hash=%q source=%v", size, fileHash, sourceHash)
	}
	stats := testAutoStats(t, a)
	if stats["total"] != float64(1) || stats["errored"] != float64(1) || stats["lastResult"] != "errored" || stats["lastError"] != "ffmpeg_failed" {
		t.Fatalf("stats=%#v", stats)
	}
	raw, _ := json.Marshal(stats)
	if strings.Contains(string(raw), "secret-clip") || strings.Contains(string(raw), "/private/path") {
		t.Fatalf("stats leaked file details: %s", raw)
	}
	if strings.Contains(logs.String(), "secret-clip") || strings.Contains(logs.String(), "/private/path") {
		t.Fatalf("log leaked file details: %s", logs.String())
	}
}

func TestVideoFaststartFailureStillUploadsOriginal(t *testing.T) {
	ctx := context.Background()
	a, fake := forwardTestAppWithWorkers(t, map[string]any{"enabled": true, "destination": "@Archive", "protect": true, "captionMode": "native"})
	testFaststartFFmpeg(t, "#!/bin/sh\necho 'failed secret-clip.mp4' >&2\nexit 1\n")
	original := testFaststartMP4("mdat")
	if _, err := a.ingestTelegramWithForward(ctx, testVideoMessage(12, 123, 1003, int64(len(original)), ""), "", "Source", "acct1", testFaststartTransport(original), nil); err != nil {
		t.Fatal(err)
	}
	eventually(t, "fallback upload with original bytes", func() bool { return len(fake.calls()) == 1 })
	call := fake.calls()[0]
	if call.body != string(original) || call.req.Size != int64(len(original)) || !call.req.Protect {
		t.Fatalf("upload body mismatch size=%d protect=%v", call.req.Size, call.req.Protect)
	}
	stored, exists := rowPath(t, a, "-1000000000123", 12)
	if !exists || stored == "" {
		t.Fatal("downloaded local file missing")
	}
	got, err := os.ReadFile(filepath.Join(a.downloadsDir, filepath.FromSlash(stored)))
	if err != nil || !bytes.Equal(got, original) {
		t.Fatalf("local file changed after failed faststart: err=%v", err)
	}
	stats := testAutoStats(t, a)
	if stats["errored"] != float64(1) || stats["lastError"] != "ffmpeg_failed" {
		t.Fatalf("stats=%#v", stats)
	}
}

func TestManualForwardEnqueueFaststartsBeforeQueueing(t *testing.T) {
	ctx := context.Background()
	a, _ := forwardTestApp(t, map[string]any{"enabled": true, "destination": "@Archive", "captionMode": "native"})
	testFaststartFFmpeg(t, appMoovCopyScript)
	original := testFaststartMP4("mdat")
	rel := "videos/manual.mp4"
	testInsertDownload(t, a, 910, "-1000000000123", 77, "manual.mp4", rel, original)
	token, err := a.sessions.Create(ctx, "admin")
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodPost, "/api/forward-queue", strings.NewReader(`{"ids":[910],"destination":"@Archive"}`))
	req.AddCookie(&http.Cookie{Name: a.sessions.CookieName(), Value: token})
	rec := httptest.NewRecorder()
	a.Handler().ServeHTTP(rec, req)
	if rec.Code != http.StatusAccepted {
		t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
	}
	optimized, err := os.ReadFile(filepath.Join(a.downloadsDir, filepath.FromSlash(rel)))
	if err != nil {
		t.Fatal(err)
	}
	if len(optimized) != 26 || string(optimized[20:24]) != "moov" {
		t.Fatalf("manual enqueue left file unoptimized: len=%d atom=%q", len(optimized), optimized[20:24])
	}
	var fileSize int64
	var fileHash string
	if err := a.db.Reader.QueryRow(`SELECT file_size,file_hash FROM downloads WHERE id=910`).Scan(&fileSize, &fileHash); err != nil {
		t.Fatal(err)
	}
	if fileSize != 26 || fileHash != testFaststartSum(optimized) {
		t.Fatalf("metadata size=%d hash=%q", fileSize, fileHash)
	}
	var queued int
	if err := a.db.Reader.QueryRow(`SELECT COUNT(*) FROM tgdl_forward_queue WHERE record_id=910 AND status='pending'`).Scan(&queued); err != nil {
		t.Fatal(err)
	}
	if queued != 1 {
		t.Fatalf("queued=%d", queued)
	}
	stats := testAutoStats(t, a)
	if stats["optimized"] != float64(1) || stats["total"] != float64(1) {
		t.Fatalf("stats=%#v", stats)
	}
}

type albumFakeForwarder struct {
	*fakeForwarder
	mu     sync.Mutex
	bodies []string
}

func (f *albumFakeForwarder) SendFiles(_ context.Context, account string, req telegram.SendFilesRequest) (string, []int, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	ids := make([]int, 0, len(req.Files))
	for _, file := range req.Files {
		body, err := io.ReadAll(file.Body)
		if err != nil {
			return "", nil, err
		}
		f.bodies = append(f.bodies, string(body))
		ids = append(ids, 100+len(ids))
	}
	return account, ids, nil
}

func (f *albumFakeForwarder) albumBodies() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.bodies...)
}

func TestManualAlbumFaststartsBeforeOpeningFiles(t *testing.T) {
	ctx := context.Background()
	a, fake := forwardTestApp(t, map[string]any{"enabled": false, "destination": "@Archive"})
	album := &albumFakeForwarder{fakeForwarder: fake}
	a.forwarder = album
	testFaststartFFmpeg(t, appMoovCopyScript)
	original := testFaststartMP4("mdat")
	testInsertDownload(t, a, 920, "-1000000000123", 78, "one.mp4", "videos/one.mp4", original)
	testInsertDownload(t, a, 921, "-1000000000123", 79, "two.mp4", "videos/two.mp4", original)
	token, err := a.sessions.Create(ctx, "admin")
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodPost, "/api/forward-queue/group", strings.NewReader(`{"ids":[920,921],"destination":"@Archive","progressId":"p1"}`))
	req.AddCookie(&http.Cookie{Name: a.sessions.CookieName(), Value: token})
	rec := httptest.NewRecorder()
	a.Handler().ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
	}
	bodies := album.albumBodies()
	if len(bodies) != 2 {
		t.Fatalf("album uploads=%d", len(bodies))
	}
	for i, body := range bodies {
		if len(body) != 26 || body[20:24] != "moov" {
			t.Fatalf("album file %d not optimized: len=%d atom=%q", i, len(body), body[20:24])
		}
	}
	for _, id := range []int64{920, 921} {
		var size int64
		var sourceHash string
		if err := a.db.Reader.QueryRow(`SELECT file_size,source_hash FROM downloads WHERE id=?`, id).Scan(&size, &sourceHash); err != nil {
			t.Fatal(err)
		}
		if size != 26 || sourceHash != testFaststartSum(original) {
			t.Fatalf("row %d size=%d source_hash=%q", id, size, sourceHash)
		}
	}
	stats := testAutoStats(t, a)
	if stats["optimized"] != float64(2) || stats["total"] != float64(2) {
		t.Fatalf("stats=%#v", stats)
	}
}

func TestFaststartAutoBroadcastsNonSensitiveEvent(t *testing.T) {
	ctx := context.Background()
	a := testFaststartApp(t, nil)
	testFaststartFFmpeg(t, appMoovCopyScript)
	server := httptest.NewServer(a.Handler())
	defer server.Close()
	token, err := a.sessions.Create(ctx, "admin")
	if err != nil {
		t.Fatal(err)
	}
	headers := http.Header{"Cookie": []string{a.sessions.CookieName() + "=" + token}}
	wsConn, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(server.URL, "http")+"/", headers)
	if err != nil {
		t.Fatal(err)
	}
	defer wsConn.Close()
	_ = wsConn.SetReadDeadline(time.Now().Add(3 * time.Second))
	original := testFaststartMP4("mdat")
	if _, err := a.IngestTelegram(ctx, testVideoMessage(13, 123, 1004, int64(len(original)), ""), "Source", testFaststartTransport(original)); err != nil {
		t.Fatal(err)
	}
	var event map[string]any
	for event == nil || event["type"] != "faststart_auto_done" {
		if err := wsConn.ReadJSON(&event); err != nil {
			t.Fatal(err)
		}
	}
	if event["result"] != "optimized" {
		t.Fatalf("event=%#v", event)
	}
	wire, _ := json.Marshal(event)
	if strings.Contains(string(wire), "clip.mp4") || strings.Contains(string(wire), a.downloadsDir) {
		t.Fatalf("ws event leaked file details: %s", wire)
	}
}
