package download

import (
	"context"
	"errors"
	"strings"
)

// UpdateOptimizedMedia records the new size/hash of a file rewritten by
// faststart. Every catalog row sharing the physical path follows the file so
// reuse and dedup keep matching it; the pre-faststart hash is retained in
// source_hash when no Telegram-original hash was recorded yet. telegram_media_size
// stays untouched because it describes the source upload, not the local bytes.
func (l *Library) UpdateOptimizedMedia(ctx context.Context, storedPath string, size int64, sha256Hex string) error {
	storedPath = strings.ReplaceAll(strings.TrimSpace(storedPath), "\\", "/")
	sha256Hex = strings.ToLower(strings.TrimSpace(sha256Hex))
	if storedPath == "" || sha256Hex == "" || size <= 0 {
		return errors.New("invalid optimized media metadata")
	}
	tx, err := l.writer.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err := tx.ExecContext(ctx, `UPDATE tgdl_file_cleanup SET path=path WHERE 0`); err != nil {
		return err
	}
	f, info, err := l.open(storedPath)
	if err != nil {
		return err
	}
	fingerprint, stampErr := fileFingerprint(f, info)
	_ = f.Close()
	if stampErr != nil {
		return stampErr
	}
	if info.Size() != size {
		return errCandidateChanged
	}
	result, err := tx.ExecContext(ctx, `UPDATE downloads SET
		source_hash=CASE WHEN source_hash IS NULL OR source_hash='' THEN file_hash ELSE source_hash END,
		file_size=?,file_hash=?
		WHERE REPLACE(file_path,char(92),'/')=?`, size, sha256Hex, storedPath)
	if err != nil {
		return err
	}
	if rows, err := result.RowsAffected(); err != nil {
		return err
	} else if rows == 0 {
		return errors.New("optimized media has no catalog row")
	}
	if _, err := tx.ExecContext(ctx, `INSERT INTO tgdl_verified_media(path,size,mtime_ns,sha256,fingerprint) VALUES(?,?,?,?,?)
		ON CONFLICT(path) DO UPDATE SET size=excluded.size,mtime_ns=excluded.mtime_ns,sha256=excluded.sha256,fingerprint=excluded.fingerprint`,
		storedPath, info.Size(), info.ModTime().UnixNano(), sha256Hex, fingerprint); err != nil {
		return err
	}
	return tx.Commit()
}
