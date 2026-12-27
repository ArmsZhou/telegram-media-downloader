package faststart

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/botnick/telegram-media-downloader/core-service/internal/hash"
)

func TestAlreadyFaststart(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "clip.mp4")
	if err := os.WriteFile(p, mp4Header("moov"), 0o644); err != nil {
		t.Fatal(err)
	}
	roots, _ := hash.NewRoots([]string{dir})
	h := &Handler{Roots: roots}
	req := httptest.NewRequest(http.MethodPost, "/v1/faststart", bytes.NewBufferString(`{"path":"`+p+`"}`))
	res := httptest.NewRecorder()
	h.ServeHTTP(res, req)
	if res.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", res.Code, res.Body.String())
	}
	var got response
	if err := json.Unmarshal(res.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if got.Status != "already" {
		t.Fatalf("response=%+v", got)
	}
}

func TestOutsideAndInvalidFiles(t *testing.T) {
	dir := t.TempDir()
	outside := filepath.Join(t.TempDir(), "outside.mp4")
	if err := os.WriteFile(outside, mp4Header("mdat"), 0o644); err != nil {
		t.Fatal(err)
	}
	roots, _ := hash.NewRoots([]string{dir})
	h := &Handler{Roots: roots}
	for _, p := range []string{outside, filepath.Join(dir, "missing.mp4")} {
		req := httptest.NewRequest(http.MethodPost, "/v1/faststart", bytes.NewBufferString(`{"path":"`+p+`"}`))
		res := httptest.NewRecorder()
		h.ServeHTTP(res, req)
		if res.Code != http.StatusForbidden && res.Code != http.StatusUnprocessableEntity {
			t.Errorf("path %q status=%d body=%s", p, res.Code, res.Body.String())
		}
	}
}

func TestOptimizesWithFfmpegWorker(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell worker fixture is POSIX-only")
	}
	dir := t.TempDir()
	p := filepath.Join(dir, "clip.mp4")
	if err := os.WriteFile(p, mp4Header("mdat"), 0o644); err != nil {
		t.Fatal(err)
	}
	ffmpeg := filepath.Join(dir, "ffmpeg")
	if err := os.WriteFile(ffmpeg, []byte("#!/bin/sh\nout=\"\"\nfor arg; do out=\"$arg\"; done\ncp \"$5\" \"$out\"\nprintf 'moov' | dd of=\"$out\" bs=1 seek=20 conv=notrunc 2>/dev/null\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FFMPEG_PATH", ffmpeg)
	roots, _ := hash.NewRoots([]string{dir})
	h := &Handler{Roots: roots}
	req := httptest.NewRequest(http.MethodPost, "/v1/faststart", bytes.NewBufferString(`{"path":"`+p+`"}`))
	res := httptest.NewRecorder()
	h.ServeHTTP(res, req)
	if res.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", res.Code, res.Body.String())
	}
	var got response
	if err := json.Unmarshal(res.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if got.Status != "optimized" || got.NewSize != int64(len(mp4Header("mdat"))) {
		t.Fatalf("response=%+v", got)
	}
}

func mp4Header(atom string) []byte {
	b := make([]byte, 24)
	binary.BigEndian.PutUint32(b[:4], 16)
	copy(b[4:8], "ftyp")
	copy(b[16:20], atom)
	binary.BigEndian.PutUint32(b[16:20], 8)
	copy(b[20:24], atom)
	return b
}

func writeFFmpeg(t *testing.T, dir, body string) string {
	t.Helper()
	path := filepath.Join(dir, "ffmpeg")
	if err := os.WriteFile(path, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	return path
}

const moovCopyScript = "#!/bin/sh\nout=\"\"\nfor arg; do out=\"$arg\"; done\ncp \"$5\" \"$out\"\nprintf 'moov' | dd of=\"$out\" bs=1 seek=20 conv=notrunc 2>/dev/null\n"

func TestOptimizeAlreadyFaststartDoesNotTouchFile(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "clip.mp4")
	original := mp4Header("moov")
	if err := os.WriteFile(p, original, 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FFMPEG_PATH", filepath.Join(dir, "missing-ffmpeg"))
	result, err := Optimize(context.Background(), p, Options{})
	if err != nil || result.Status != StatusAlready {
		t.Fatalf("result=%+v err=%v", result, err)
	}
	got, _ := os.ReadFile(p)
	if !bytes.Equal(got, original) {
		t.Fatal("already-optimized file was changed")
	}
}

func TestOptimizeSkipsNonMP4AndMissingFFmpeg(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "video.mkv")
	original := []byte("not-an-mp4-container")
	if err := os.WriteFile(p, original, 0o644); err != nil {
		t.Fatal(err)
	}
	result, err := Optimize(context.Background(), p, Options{})
	if !errors.Is(err, ErrNotMP4) || result.Status != StatusSkipped || result.Reason != ReasonNonMP4 {
		t.Fatalf("result=%+v err=%v", result, err)
	}
	if got, _ := os.ReadFile(p); !bytes.Equal(got, original) {
		t.Fatal("non-MP4 file was changed")
	}

	mp4 := filepath.Join(dir, "clip.mp4")
	if err := os.WriteFile(mp4, mp4Header("mdat"), 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FFMPEG_PATH", filepath.Join(dir, "does-not-exist"))
	result, err = Optimize(context.Background(), mp4, Options{})
	if !errors.Is(err, ErrFFmpegUnavailable) || result.Status != StatusSkipped || result.Reason != ReasonFFmpegUnavailable {
		t.Fatalf("result=%+v err=%v", result, err)
	}
	if got, _ := os.ReadFile(mp4); !bytes.Equal(got, mp4Header("mdat")) {
		t.Fatal("source changed when ffmpeg was missing")
	}
	assertOnlyFiles(t, dir, "clip.mp4", "video.mkv")
}

func TestOptimizeNeedsRewriteAndReportsChecksum(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell worker fixture is POSIX-only")
	}
	dir := t.TempDir()
	p := filepath.Join(dir, "clip.mp4")
	if err := os.WriteFile(p, mp4Header("mdat"), 0o640); err != nil {
		t.Fatal(err)
	}
	ffmpeg := writeFFmpeg(t, dir, moovCopyScript)
	result, err := Optimize(context.Background(), p, Options{FFmpeg: ffmpeg})
	if err != nil || result.Status != StatusOptimized || result.NewSize != 24 {
		t.Fatalf("result=%+v err=%v", result, err)
	}
	data, err := os.ReadFile(p)
	if err != nil {
		t.Fatal(err)
	}
	atom, err := secondAtom(p)
	if err != nil || atom != "moov" {
		t.Fatalf("atom=%q err=%v", atom, err)
	}
	sum := sha256.Sum256(data)
	if result.SHA256 != hex.EncodeToString(sum[:]) {
		t.Fatalf("sha=%q want %q", result.SHA256, hex.EncodeToString(sum[:]))
	}
	info, _ := os.Stat(p)
	if info.Mode().Perm() != 0o640 {
		t.Fatalf("mode=%v want 0640", info.Mode().Perm())
	}
	assertOnlyFiles(t, dir, "clip.mp4", "ffmpeg")
}

func TestOptimizeFailureDegradesAndCleansTempFiles(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell worker fixture is POSIX-only")
	}
	dir := t.TempDir()
	p := filepath.Join(dir, "clip.mp4")
	original := mp4Header("mdat")
	if err := os.WriteFile(p, original, 0o644); err != nil {
		t.Fatal(err)
	}
	cases := []struct {
		name   string
		script string
		reason string
	}{
		{"ffmpeg fails", "#!/bin/sh\necho 'failed reading secret-clip.mp4' >&2\nexit 1\n", ReasonFFmpegFailed},
		{"invalid output", "#!/bin/sh\nout=\"\"\nfor arg; do out=\"$arg\"; done\ncp \"$5\" \"$out\"\n", ReasonInvalidOutput},
		{"size sanity", "#!/bin/sh\nout=\"\"\nfor arg; do out=\"$arg\"; done\ncp \"$5\" \"$out\"\nprintf 'moov' | dd of=\"$out\" bs=1 seek=20 conv=notrunc 2>/dev/null\nprintf '01234567890123456789' >> \"$out\"\n", ReasonSizeCheck},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ffmpeg := writeFFmpeg(t, dir, tc.script)
			result, err := Optimize(context.Background(), p, Options{FFmpeg: ffmpeg})
			if err == nil || result.Status != StatusErrored || result.Reason != tc.reason {
				t.Fatalf("result=%+v err=%v", result, err)
			}
			if got, _ := os.ReadFile(p); !bytes.Equal(got, original) {
				t.Fatal("original changed after failed optimization")
			}
			assertOnlyFiles(t, dir, "clip.mp4", "ffmpeg")
		})
	}
}

func TestOptimizeRollsBackWhenMetadataCommitFails(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell worker fixture is POSIX-only")
	}
	dir := t.TempDir()
	p := filepath.Join(dir, "clip.mp4")
	original := mp4Header("mdat")
	if err := os.WriteFile(p, original, 0o644); err != nil {
		t.Fatal(err)
	}
	ffmpeg := writeFFmpeg(t, dir, moovCopyScript)
	result, err := Optimize(context.Background(), p, Options{
		FFmpeg: ffmpeg,
		OnCommit: func(context.Context, string, int64, string) error {
			return errors.New("metadata transaction failed")
		},
	})
	if err == nil || result.Status != StatusErrored || result.Reason != ReasonCommitFailed {
		t.Fatalf("result=%+v err=%v", result, err)
	}
	if got, _ := os.ReadFile(p); !bytes.Equal(got, original) {
		t.Fatal("original was not restored after commit failure")
	}
	assertOnlyFiles(t, dir, "clip.mp4", "ffmpeg")
}

func TestOptimizeSerializesSamePathConcurrentCalls(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell worker fixture is POSIX-only")
	}
	dir := t.TempDir()
	p := filepath.Join(dir, "clip.mp4")
	if err := os.WriteFile(p, mp4Header("mdat"), 0o644); err != nil {
		t.Fatal(err)
	}
	ffmpeg := writeFFmpeg(t, dir, "#!/bin/sh\nout=\"\"\nfor arg; do out=\"$arg\"; done\nsleep 0.1\ncp \"$5\" \"$out\"\nprintf 'moov' | dd of=\"$out\" bs=1 seek=20 conv=notrunc 2>/dev/null\n")
	results := make([]Result, 2)
	errs := make([]error, 2)
	var wg sync.WaitGroup
	for i := range results {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			results[i], errs[i] = Optimize(context.Background(), p, Options{FFmpeg: ffmpeg})
		}(i)
	}
	wg.Wait()
	if errs[0] != nil || errs[1] != nil {
		t.Fatalf("errs=%v", errs)
	}
	count := map[string]int{}
	for _, r := range results {
		count[r.Status]++
	}
	if count[StatusOptimized] != 1 || count[StatusAlready] != 1 {
		t.Fatalf("concurrent results=%+v", results)
	}
	assertOnlyFiles(t, dir, "clip.mp4", "ffmpeg")
}

func TestOptimizeCancellationCleansUp(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell worker fixture is POSIX-only")
	}
	dir := t.TempDir()
	p := filepath.Join(dir, "clip.mp4")
	original := mp4Header("mdat")
	if err := os.WriteFile(p, original, 0o644); err != nil {
		t.Fatal(err)
	}
	ffmpeg := writeFFmpeg(t, dir, "#!/bin/sh\nexec sleep 5\n")
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	result, err := Optimize(ctx, p, Options{FFmpeg: ffmpeg})
	if !errors.Is(err, context.DeadlineExceeded) || result.Status != StatusSkipped || result.Reason != ReasonCancelled {
		t.Fatalf("result=%+v err=%v", result, err)
	}
	if got, _ := os.ReadFile(p); !bytes.Equal(got, original) {
		t.Fatal("source changed after cancellation")
	}
	assertOnlyFiles(t, dir, "clip.mp4", "ffmpeg")
}

func assertOnlyFiles(t *testing.T, dir string, want ...string) {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	got := make([]string, 0, len(entries))
	for _, entry := range entries {
		got = append(got, entry.Name())
	}
	if strings.Join(got, "\n") != strings.Join(want, "\n") {
		t.Fatalf("dir entries=%v want %v", got, want)
	}
}
