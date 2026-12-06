from __future__ import annotations

import hashlib
import json
import os
import fcntl
import re
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .core import Article, PublishResult, content_fingerprint
from .renderer import plain_markdown_text
from .http import HTTPFailure, private_json


class ResultLedger:
    def __init__(self, directory: Path):
        self.directory = directory

    @contextmanager
    def _locked(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.directory / '.publish.lock', os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    @staticmethod
    def _read(path: Path):
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                raise ValueError('not an object')
            return data
        except (ValueError, OSError):
            raise HTTPFailure('本地发布记录无法读取；停止提交，请先恢复记录', kind='local_state_invalid') from None

    @staticmethod
    def _remote_write(record):
        return bool(record.get('remote_id')) and record.get('stage') in ('draft', 'submitted')

    def tracked_records(self) -> list[tuple[Path, dict]]:
        """Return the local submission records still shown by list/verify."""
        with self._locked():
            return [(path, data) for path in sorted(self.directory.glob('*.json'))
                    if (data := self._read(path)).get('tracked') is not False]

    def untrack_records(self, records: list[tuple[str, str | None]]) -> int:
        """Hide selected entries without erasing publication history."""
        with self._locked():
            selected = []
            for record_id, saved_at in records:
                if Path(record_id).name != record_id or '/' in record_id or '\\' in record_id:
                    raise HTTPFailure('跟踪编号无效，未修改记录', kind='local_state_invalid')
                path = self.directory / f'{record_id}.json'
                data = self._read(path)
                if data.get('tracked') is False or data.get('saved_at') != saved_at:
                    raise HTTPFailure('跟踪记录已发生变化，未修改记录；请重新执行 list-delete',
                                      kind='local_state_invalid')
                selected.append((path, data))
            now = datetime.now(timezone.utc).isoformat()
            for path, data in selected:
                data.update(tracked=False, untracked_at=now)
                private_json(path, data)
            return len(selected)

    @staticmethod
    def _id_from_url(platform: str, url: str | None) -> str | None:
        if not isinstance(url, str):
            return None
        parsed = urlsplit(url)
        if parsed.scheme != 'https':
            return None
        patterns = {
            'zhihu': ('zhuanlan.zhihu.com', r'/p/(\d+)(?:/edit)?/?'),
            'xiaohongshu': ('www.xiaohongshu.com', r'/explore/([0-9a-f]{24})/?'),
            'netease': ('www.163.com', r'/dy/article/([A-Za-z0-9_-]+)\.html'),
            'sohu': ('www.sohu.com', r'/a/(\d+)_\d+/?'),
        }
        host, pattern = patterns.get(platform, ('', ''))
        if parsed.hostname != host:
            return None
        match = re.fullmatch(pattern, parsed.path)
        return match.group(1) if match else None

    def _path(self, platform: str, article: Article) -> Path:
        if article.submission_key is not None:
            return self._submission_path(platform, article.submission_key)
        content = json.dumps([article.title, article.body], ensure_ascii=False).encode("utf-8")
        digest = hashlib.sha256(content).hexdigest()[:20]
        return self.directory / f"{platform}-{digest}.json"

    def _submission_path(self, platform: str, submission_key: str) -> Path:
        digest = hashlib.sha256(submission_key.encode("utf-8")).hexdigest()
        return self.directory / f"{platform}-submission-{digest}.json"

    def task_record(self, platform: str, submission_key: str, task_id: str) -> dict:
        """Recover this task's original receipt without reading temporary media."""
        with self._locked():
            path = self._submission_path(platform, submission_key)
            return self._task_record(path, task_id)

    def legacy_task_record(self, platform: str, task_id: str) -> dict:
        """Find a pre-submission-key receipt, even if its media directory is gone."""
        with self._locked():
            for path in self.directory.glob(f"{platform}-*.json"):
                if path.name.startswith(f"{platform}-submission-"):
                    continue
                data = self._read(path)
                if data.get("task_id") == task_id:
                    return data
            return {}

    def _task_record(self, path: Path, task_id: str) -> dict:
        for candidate in [path, *self.directory.glob(f"{path.stem}-attempt-*.json")]:
            if candidate.exists():
                data = self._read(candidate)
                if data.get("task_id") == task_id:
                    return data
        return {}

    def migrate_record(self, platform: str, article: Article, *, original_cover=None):
        """Associate a legacy record only after recomputing its original full-input key."""
        with self._locked():
            path = self._path(platform, article)
            if original_cover is not None:
                digest = hashlib.sha256(article.title.encode() + article.body.encode() + original_cover.encode() + article.cover.read_bytes()).hexdigest()[:20]
                path = self.directory / f'{platform}-{digest}.json'
            if not path.is_file():
                raise HTTPFailure('原稿、原封面路径及文件字节未匹配旧记录，未修改任何记录', kind='legacy_record_mismatch')
            data = self._read(path)
            wanted = content_fingerprint(platform, article.title, article.body)
            if data.get('content_check') and any(data['content_check'].get(key) != value for key, value in wanted.items()):
                raise HTTPFailure('已有记录内容指纹冲突，未修改', kind='local_state_invalid')
            data.setdefault('content_check', wanted)
            data.setdefault('legacy_migration', {'original_cover': original_cover, 'source_record': path.name,
                'at': datetime.now(timezone.utc).isoformat(), 'basis': 'exact_original_key'})
            if original_cover is not None:
                # The old hash had no delimiter between title/body. Preserve its ambiguity conservatively.
                data['legacy_migration']['text_sha256'] = hashlib.sha256((article.title + article.body).encode()).hexdigest()
            private_json(path, data)
            return path

    def begin_attempt(self, platform: str, article: Article) -> Path:
        """Record a new submission attempt while preserving earlier attempts."""
        with self._locked():
            path = self._path(platform, article)
            if path.exists():
                self._read(path)  # Never replace a damaged record.
                archive = path.with_name(f'{path.stem}-attempt-{uuid.uuid4().hex}.json')
                os.replace(path, archive)
            return self._save(platform, article, PublishResult(
                'pending', '已开始提交；中断后请先回查', platform=platform))

    def begin_task_attempt(
        self,
        platform: str,
        article: Article,
        task_id: str,
        *,
        deleted_remote_id: str | None = None,
    ) -> str:
        """Start one app task once, preserving older submission evidence."""
        with self._locked():
            path = self._path(platform, article)
            state = self._task_attempt_status(path, platform, task_id, deleted_remote_id)
            if state != "ready":
                return state
            if path.exists():
                archive = path.with_name(f"{path.stem}-attempt-{uuid.uuid4().hex}.json")
                os.replace(path, archive)
            started = self._save(
                platform,
                article,
                PublishResult(
                    "pending", "提交已开始；异常后先回查状态", platform=platform
                ),
            )
            current = self._read(started)
            current["task_id"] = task_id
            private_json(started, current)
            return "started"

    def task_attempt_status(self, platform: str, submission_key: str, task_id: str,
                            *, deleted_remote_id: str | None = None) -> str:
        """Inspect submission evidence without reserving or starting a write."""
        with self._locked():
            return self._task_attempt_status(self._submission_path(platform, submission_key),
                                             platform, task_id, deleted_remote_id)

    def _task_attempt_status(self, path, platform, task_id, deleted_remote_id):
        if self._task_record(path, task_id):
            return "replayed"
        if not path.exists():
            return "ready"
        previous = self._read(path)
        if deleted_remote_id is not None:
            return "ready" if str(previous.get("remote_id") or "") == deleted_remote_id else "blocked"
        if platform == "sohu" and (previous.get("url") or previous.get("stage") in {"draft", "submitted"}):
            return "blocked"
        if (
            platform == previous.get("platform") == "netease"
            and previous.get("status") == "pending"
            # This legacy error was raised before the title could be filled.
            and previous.get("message") == "网易浏览器发布停止：网易 v4 编辑器未能加载（可能被带离编辑器路由）"
            and not any(previous.get(field) for field in ("stage", "remote_id", "url", "remote_metadata"))
        ):
            return "ready"
        rejected_wechat = (platform == 'wechat' and previous.get('verification') == 'rejected'
                           and str(previous.get('remote_id') or '').startswith('publish:'))
        if previous.get("status") != "failed" or (previous.get("remote_id") and not rejected_wechat):
            return "blocked"
        return "ready"

    def save(self, platform: str, article: Article, result: PublishResult) -> Path:
        with self._locked():
            return self._save(platform, article, result)

    def _save(self, platform: str, article: Article, result: PublishResult) -> Path:
        path = self._path(platform, article)
        previous = self._read(path) if path.exists() else {}
        now = datetime.now(timezone.utc).isoformat()
        reserved = previous.get('reserved_at', previous.get('saved_at', now))
        payload = {"title": article.title, **previous, **asdict(result), "platform": platform,
                   "saved_at": now, 'reserved_at': reserved, 'tracked': True}
        payload.setdefault('content_check', content_fingerprint(platform, article.title, article.body))
        payload.setdefault('verify_check', content_fingerprint(platform, article.title,
                                                               plain_markdown_text(article.body)))
        private_json(path, payload)
        return path

    def checkpoint(self, platform: str, article: Article, stage: str, remote_id: str):
        with self._locked():
            path = self._path(platform, article)
            payload = self._read(path) if path.exists() else {'status': 'pending', 'platform': platform}
            proof = payload.setdefault('content_check', content_fingerprint(platform, article.title, article.body))
            payload.setdefault('verify_check', content_fingerprint(platform, article.title,
                                                                   plain_markdown_text(article.body)))
            if stage == 'uploaded':
                image = remote_id if isinstance(remote_id, dict) else {'id': remote_id}
                proof.setdefault('media', []).append(str(image['id']))
                if image.get('pixel_sha256'):
                    proof.setdefault('media_pixels', []).append(str(image['pixel_sha256']))
                if image.get('profile'):
                    proof.setdefault('media_profiles', []).append(list(image['profile']))
                payload['stage'] = stage
            elif stage in ('draft', 'submitted'):
                payload.update(stage=stage, remote_id=str(remote_id))
            else:
                raise ValueError('未知的发布检查点阶段')
            private_json(path, payload)

    def _matching(self, platform: str, remote_id: str):
        matches = [(path, self._read(path)) for path in self.directory.glob(f'{platform}-*.json')]
        matches = [(path, data) for path, data in matches
                   if (str(data.get('remote_id', '')) == remote_id and self._remote_write(data))
                   or (not data.get('remote_id') and self._id_from_url(platform, data.get('url')) == remote_id)]
        if len(matches) > 1:
            raise HTTPFailure('多个本地记录使用同一远端 ID；需先核对记录', kind='local_state_invalid')
        return matches[0] if matches else (None, {})

    def verification_evidence(self, platform: str, remote_id: str, article: Article | None = None):
        with self._locked():
            _, record = self._matching(platform, remote_id)
            original = record.get('content_check', {}).copy()
            proof = record.get('verify_check', {}).copy()
            if isinstance(original.get('media'), list):
                proof['media'] = list(original['media'])
            if isinstance(original.get('media_pixels'), list):
                proof['media_pixels'] = list(original['media_pixels'])
            if isinstance(original.get('media_profiles'), list):
                proof['media_profiles'] = list(original['media_profiles'])
            if article is not None:
                provided = content_fingerprint(platform, article.title, article.body)
                if 'sha256' in original and any(original.get(key) != value for key, value in provided.items()):
                    raise ValueError('核验稿件与原提交指纹不同，停止核验')
                proof.update(content_fingerprint(platform, article.title,
                                                 plain_markdown_text(article.body)))
                if platform == 'xiaohongshu':
                    from .platforms.xiaohongshu.client import image_profile, pixel_fingerprint
                    proof['media_pixels'] = [pixel_fingerprint(path) for path in article.all_images()]
                    proof['media_profiles'] = [image_profile(path) for path in article.all_images()]
            return proof

    def reconcile(self, platform: str, remote_id: str, result: PublishResult, *, evidence=None) -> bool:
        """Only update an already checkpointed article; this does not submit anything."""
        if result.platform not in (None, platform) or result.status not in ('published', 'pending', 'failed', 'draft', 'deleted'):
            raise ValueError('核验结果的平台或状态无效')
        with self._locked():
            path, data = self._matching(platform, remote_id)
            if path is None:
                return False
            now = datetime.now(timezone.utc).isoformat()
            data.setdefault('reserved_at', data.get('saved_at', now))
            data.setdefault('remote_id', str(remote_id))
            data.setdefault('stage', 'draft' if result.status == 'draft' else 'submitted')
            # A temporary unreadable result cannot erase a confirmed publication or deletion.
            if data.get('status') == 'published':
                data['last_published'] = {key: data.get(key) for key in ('status', 'message', 'url', 'saved_at', 'verification')}
            if not (data.get('status') in ('published', 'deleted') and result.status == 'pending'
                    and result.verification != 'mismatch'):
                fields = asdict(result)
                if result.status != 'deleted' and fields['url'] is None and data.get('url'):
                    fields['url'] = data['url']
                data.update(fields, platform=platform)
            if result.verification in ('verified', 'published') and evidence and evidence.get('sha256'):
                data['verify_check'] = {key: evidence[key] for key in ('version', 'sha256') if key in evidence}
                if isinstance(evidence.get('media_pixels'), list):
                    data['verify_check']['media_pixels'] = list(evidence['media_pixels'])
                if isinstance(evidence.get('media_profiles'), list):
                    data['verify_check']['media_profiles'] = list(evidence['media_profiles'])
            data.update(saved_at=now, last_verification={**asdict(result), 'at': now})
            private_json(path, data)
            return True
