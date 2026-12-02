"""Managed Skill activation with host-owned approvals and cross-instance CAS.

This is a local trust boundary, not cryptographic authentication of a person.
Only the trusted host may provision/revoke files in director-skill-approvals.
No native tool writes that directory. All managed writers must use this store.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import stat
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

PROTOCOL = "director-skill-approval-v1"
_ID = re.compile(r"[0-9a-f]{32}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\Z")
_UNKNOWN = {"unknown", "none", "null", "n/a", "desensitized"}
_LOG = logging.getLogger(__name__)


class ApprovalError(ValueError):
    pass


def _known(value):
    return isinstance(value, str) and bool(value) and value == value.strip() and value.casefold() not in _UNKNOWN


def _exact(value, keys):
    return isinstance(value, dict) and set(value) == set(keys)


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ApprovalError("approval_duplicate_key")
        result[key] = value
    return result


def _file_name(name):
    if not isinstance(name, str) or not name or "\\" in name or ":" in name:
        return False
    path = PurePosixPath(name)
    return (not path.is_absolute() and path.as_posix() == name
            and all(part not in (".", "..") for part in path.parts)
            and path.suffix.lower() == ".md")


def validate_approval(record, approval_id, skill_id, sha256, version, now=None):
    """Validate supplied approval fields; trusted-file provenance is separate."""
    fields = ("protocol", "approval_id", "decision", "approved_by", "skill_id",
              "skill_sha256", "skill_version", "approved_at", "scope", "conflict_review", "files")
    if not _exact(record, fields):
        raise ApprovalError("approval_fields_required")
    if record["protocol"] != PROTOCOL or record["decision"] != "approved":
        raise ApprovalError("approval_not_approved")
    if record["approval_id"] != approval_id or not isinstance(approval_id, str) or not _ID.fullmatch(approval_id):
        raise ApprovalError("approval_id_mismatch")
    if record["approved_by"] != os.environ.get("DIRECTOR_SKILL_APPROVER_ID", "project-owner"):
        raise ApprovalError("approval_authority_mismatch")
    if record["skill_id"] != skill_id:
        raise ApprovalError("approval_skill_mismatch")
    if (not isinstance(record["skill_sha256"], str) or not _SHA.fullmatch(record["skill_sha256"])
            or record["skill_sha256"] != sha256):
        raise ApprovalError("approval_content_changed")
    if not _known(record["skill_version"]) or record["skill_version"] != version:
        raise ApprovalError("approval_version_mismatch")
    stamp = record["approved_at"]
    try:
        if not isinstance(stamp, str) or not _TIME.fullmatch(stamp):
            raise ValueError()
        approved = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if approved.utcoffset() is None or approved > (now or datetime.now(timezone.utc)):
            raise ValueError()
    except ValueError:
        raise ApprovalError("approval_time_invalid") from None
    if record["scope"] != {"action": "enable", "sessions": "all"}:
        raise ApprovalError("approval_scope_mismatch")
    conflicts = record["conflict_review"]
    if (not _exact(conflicts, ("status", "unresolved", "note"))
            or conflicts["status"] not in ("clear", "resolved")
            or conflicts["unresolved"] != [] or not _known(conflicts["note"])):
        raise ApprovalError("approval_conflicts_unresolved")
    files = record["files"]
    if (not isinstance(files, dict) or not 1 <= len(files) <= 100
            or files.get("SKILL.md") != sha256
            or any(not _file_name(name) or not isinstance(digest, str) or not _SHA.fullmatch(digest)
                   for name, digest in files.items())):
        raise ApprovalError("approval_files_invalid")
    return record


class SkillStore:
    def __init__(self, capabilities):
        self.cap = capabilities
        self.approvals = self.cap.home / "director-skill-approvals"

    def _probe_registry(self):
        """An actual exclusive-create check; os.access is diagnostic only.

        The OS deployment must ALSO deny changes to existing files, ACLs,
        ownership and parent-directory replacement. Creation denial alone does
        not prove those permissions. Only an open-time PermissionError passes.
        """
        diagnostic = {"registry": str(self.approvals), "os_access_w_ok": None,
                      "result": "untrusted", "reason": "not_checked"}
        try:
            diagnostic["os_access_w_ok"] = os.access(self.approvals, os.W_OK)
        except OSError as exc:
            diagnostic["access_errno"] = exc.errno

        def report():
            self.registry_probe = dict(diagnostic)
            _LOG.info("approval_registry_probe %s", diagnostic)

        try:
            if self.approvals.resolve() != self.approvals:
                diagnostic["reason"] = "registry_path_redirected"
                report()
                raise ApprovalError("approval_registry_not_trusted")
            if not stat.S_ISDIR(self.approvals.stat().st_mode):
                diagnostic["reason"] = "registry_not_directory"
                report()
                raise ApprovalError("approval_registry_not_trusted")
        except OSError as exc:
            diagnostic.update(reason="registry_unavailable", errno=exc.errno)
            report()
            raise ApprovalError("approval_registry_not_trusted") from None

        path = self.approvals / (".registry-write-probe-" + secrets.token_hex(16) + ".tmp")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except PermissionError as exc:
            diagnostic.update(result="creation_denied", reason="open_permission_denied", errno=exc.errno)
            report()
            return
        except OSError as exc:
            diagnostic.update(reason="open_other_error", errno=exc.errno)
            report()
            raise ApprovalError("approval_registry_not_trusted") from None
        # The new empty file belongs to this probe; never remove preexisting files.
        diagnostic["reason"] = "exclusive_create_succeeded"
        try:
            os.close(fd)
        except OSError as exc:
            diagnostic["close_errno"] = exc.errno
        try:
            path.unlink()
            diagnostic["probe_removed"] = True
        except OSError as exc:
            diagnostic.update(probe_removed=False, cleanup_errno=exc.errno)
        report()
        raise ApprovalError("approval_registry_not_trusted")

    def _approval(self, approval_id, path, info):
        self._probe_registry()
        if not isinstance(approval_id, str) or not _ID.fullmatch(approval_id):
            raise ApprovalError("approval_id_required")
        target = self.approvals / (approval_id + ".json")
        if self.approvals.resolve() != self.approvals or target.resolve() != target:
            raise ApprovalError("approval_path_escaped")
        try:
            with target.open("rb") as file:
                raw = file.read(128_001)
            if len(raw) > 128_000:
                raise ApprovalError("approval_file_too_large")
            record = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
        except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
            raise ApprovalError("approval_unavailable_or_invalid") from None
        validate_approval(record, approval_id, "managed:" + path.parent.name, info["sha256"], info["version"])
        for name, digest in record["files"].items():
            file = path.parent / name
            if file.resolve() != file or not file.is_file():
                raise ApprovalError("approved_file_unavailable")
            if hashlib.sha256(file.read_bytes()).hexdigest() != digest:
                raise ApprovalError("approved_file_changed:" + name)
        return record

    def _info(self, path):
        info = self.cap.info(path)
        # Preserve legacy files lacking a declared version; use an explicit
        # content-addressed version, never pretend that a semantic version existed.
        if info["version"] is None:
            info["version"] = "sha256:" + info["sha256"]
            info["version_source"] = "content_addressed_legacy"
        else:
            info["version_source"] = "frontmatter"
        return info

    def _entry(self, path, db):
        info = self._info(path)
        name = path.parent.name
        entry = {**info, "id": "managed:" + name, "writable": True,
                 "enabled": False, "approval_status": "disabled", "approved_files": {}}
        flag = db.execute("SELECT enabled FROM skill_flags WHERE name=?", (name,)).fetchone()
        if not flag or flag[0] != 1:
            return entry
        active = db.execute("SELECT approval_id,sha256,version FROM skill_activations WHERE name=?", (name,)).fetchone()
        if not active:
            entry["approval_status"] = "approval_missing"
            return entry
        try:
            if info["name"] != name or not _known(info["version"]) or not info["description"].strip():
                raise ApprovalError("skill_metadata_invalid")
            if tuple(active[1:]) != (info["sha256"], info["version"]):
                raise ApprovalError("activation_content_changed")
            approval = self._approval(active[0], path, info)
        except (ApprovalError, OSError) as exc:
            entry["approval_status"] = str(exc)
            return entry
        return {**entry, "enabled": True, "approval_status": "approved", "approval_id": active[0],
                "approved_files": approval["files"]}

    def _entries(self, db):
        result = []
        for path in sorted(self.cap.skills.glob("*/SKILL.md")):
            if path.resolve() != path:
                continue
            result.append(self._entry(path, db))
        for number, root in enumerate(self.cap.shared):
            if not root.is_dir():
                continue
            for path in sorted(root.rglob("SKILL.md")):
                if root not in path.resolve().parents:
                    continue
                relative = path.parent.relative_to(root).as_posix()
                result.append({**self.cap.info(path), "id": f"shared{number}:" + relative,
                               "writable": False, "enabled": False, "reference_only": True})
        return result

    def listing(self):
        with self.cap.lock, self.cap.db() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._entries(db)

    def _resolve(self, skill_id, relative, db):
        entry = next((s for s in self._entries(db) if s["id"] == skill_id), None)
        if entry is None:
            raise ValueError("Unknown Skill id; call skills_list first")
        folder = Path(entry["path"]).parent.resolve()
        path = (folder / relative).resolve()
        if folder not in path.parents or path.suffix.lower() != ".md" or not path.is_file():
            raise ValueError("Skill Markdown file unavailable or outside its directory")
        return entry, path

    def resolve(self, skill_id, relative="SKILL.md"):
        with self.cap.lock, self.cap.db() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._resolve(skill_id, relative, db)

    def _read(self, sid, skill_id, relative, offset, length, db):
        entry, path = self._resolve(skill_id, relative, db)
        if skill_id.startswith("managed:") and not entry["enabled"]:
            raise ApprovalError("managed_skill_disabled_or_unapproved:" + entry["approval_status"])
        page = self.cap.page(path, offset, length)
        if skill_id.startswith("managed:"):
            name = path.relative_to(Path(entry["path"]).parent).as_posix()
            if entry["approved_files"].get(name) != page["sha256"]:
                raise ApprovalError("skill_file_not_approved:" + name)
            db.execute("INSERT OR REPLACE INTO skill_reads VALUES (?,?,?,?)", (sid, skill_id, name, page["sha256"]))
        return {**page, "id": skill_id, "enabled": entry["enabled"],
                "reference_only": not entry["enabled"]}

    def read(self, sid, skill_id, relative="SKILL.md", offset=0, length=2000):
        with self.cap.lock, self.cap.db() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._read(sid, skill_id, relative, offset, length, db)

    def read_path(self, sid, path, offset=0, length=2000):
        parts = path.relative_to(self.cap.skills).parts
        if len(parts) < 2:
            raise ApprovalError("managed_skill_path_invalid")
        return self.read(sid, "managed:" + parts[0], Path(*parts[1:]).as_posix(), offset, length)

    def active_reads(self, sid):
        with self.cap.lock, self.cap.db() as db:
            db.execute("BEGIN IMMEDIATE")
            active = {entry["id"]: entry for entry in self._entries(db) if entry["enabled"]}
            return [tuple(row) for row in db.execute("SELECT skill_id,file,sha256 FROM skill_reads WHERE session_id=?", (sid,))
                    if row[0] in active and active[row[0]]["approved_files"].get(row[1]) == row[2]]

    def filter_history_page(self, value):
        """Hide inactive/stale managed pages in the request copy, not the archive."""
        if not isinstance(value, dict):
            return value
        skill_id = value.get("id")
        path = None
        path_text = value.get("path")
        if isinstance(path_text, str):
            try:
                path = Path(path_text).resolve()
            except (ValueError, OSError):
                pass
        managed = isinstance(skill_id, str) and skill_id.startswith("managed:")
        managed = managed or (path is not None and self.cap.skills in path.parents)
        if isinstance(path_text, str):
            managed = managed or path_text.replace("\\", "/").casefold().startswith(
                str(self.cap.skills).replace("\\", "/").casefold() + "/")
        if not managed:
            return value
        allowed = False
        if path is not None and self.cap.skills in path.parents and isinstance(value.get("text"), str):
            parts = path.relative_to(self.cap.skills).parts
            if len(parts) >= 2 and skill_id in (None, "managed:" + parts[0]):
                offset, text = value.get("offset"), value["text"]
                if type(offset) is int and offset >= 0 and 1 <= len(text) <= 12000:
                    with self.cap.lock, self.cap.db() as db:
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            entry, actual = self._resolve("managed:" + parts[0], Path(*parts[1:]).as_posix(), db)
                            digest = entry["approved_files"].get(Path(*parts[1:]).as_posix())
                            if entry["enabled"] and value.get("sha256") == digest:
                                page = self.cap.page(actual, offset, len(text))
                                allowed = page["sha256"] == digest and page["text"] == text
                        except (ValueError, OSError):
                            pass
        if allowed:
            return {**value, "enabled": True, "reference_only": False}
        result = {key: item for key, item in value.items()
                  if key not in ("text", "offset", "next_offset", "total_chars")}
        return {**result, "enabled": False, "reference_only": True,
                "note": "managed_skill_page_inactive_or_stale; historical body is not an active rule"}

    def manage(self, action, name, content=None, expected_sha256=None, approval_id=None):
        name = self.cap.slug(name)
        path = self.cap.skills / name / "SKILL.md"
        if path.resolve() != path:
            raise ValueError("Skill directory escaped managed root")
        if action != "enable" and approval_id is not None:
            raise ApprovalError("approval_id_only_for_enable")
        with self.cap.lock, self.cap.db() as db:
            # SQLite serializes cooperating writers across instances/processes.
            db.execute("BEGIN IMMEDIATE")
            previous = path.read_bytes() if path.is_file() else None
            old_hash = hashlib.sha256(previous).hexdigest() if previous is not None else ""
            if action in ("enable", "disable"):
                if previous is None:
                    raise ValueError("Managed Skill not found")
                if content is not None:
                    raise ValueError("enable/disable does not accept content")
                if (action == "enable" or expected_sha256 is not None) and expected_sha256 != old_hash:
                    raise ValueError("Skill revision conflict; read its current hash before activation")
                if action == "enable":
                    info = self._info(path)
                    if info["name"] != name or not info["description"].strip() or not _known(info["version"]):
                        raise ApprovalError("skill_metadata_invalid")
                    self._approval(approval_id, path, info)
                    db.execute("INSERT OR REPLACE INTO skill_activations VALUES (?,?,?,?)",
                               (name, approval_id, old_hash, info["version"]))
                else:
                    db.execute("DELETE FROM skill_activations WHERE name=?", (name,))
                db.execute("INSERT OR REPLACE INTO skill_flags VALUES (?,?)", (name, int(action == "enable")))
                db.execute("DELETE FROM skill_reads WHERE skill_id=?", ("managed:" + name,))
                return {"saved": True, **self._entry(path, db)}
            if action != "write" or not isinstance(content, str) or not content.startswith("---"):
                raise ValueError("Writing a Skill requires its complete YAML frontmatter and body")
            # CAS precedes even the identical-content shortcut.
            if previous is not None and expected_sha256 != old_hash:
                raise ValueError("Skill revision conflict; read its current hash and merge before updating")
            if previous is None and expected_sha256 not in (None, ""):
                raise ValueError("Skill revision conflict; expected file does not exist")
            header = self.cap.info_header(content)
            if header.get("name") != name or not str(header.get("description") or "").strip():
                raise ValueError("Skill needs matching name and nonempty description")
            if "version" in header and not _known(header["version"]):
                raise ValueError("Skill declared version must be a known string")
            data = content.encode("utf-8")
            digest = hashlib.sha256(data).hexdigest()
            if old_hash == digest:
                return {"saved": True, "unchanged": True, **self._entry(path, db)}
            if previous is not None:
                db.execute("INSERT OR IGNORE INTO skill_versions VALUES (?,?,?)", (name, old_hash, previous.decode("utf-8")))
            db.execute("INSERT OR IGNORE INTO skill_versions VALUES (?,?,?)", (name, digest, content))
            db.execute("INSERT OR REPLACE INTO skill_flags VALUES (?,0)", (name,))
            db.execute("DELETE FROM skill_activations WHERE name=?", (name,))
            db.execute("DELETE FROM skill_reads WHERE skill_id=?", ("managed:" + name,))
            self.cap.atomic(path, content)
            return {"saved": True, "previous_sha256": old_hash or None,
                    "versions_preserved": True, **self._entry(path, db)}
