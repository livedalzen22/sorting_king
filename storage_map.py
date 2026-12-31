import ctypes
import os
from dataclasses import dataclass
from typing import Dict, Optional


@dataclass(frozen=True)
class StorageMapping:
    backend: str          # "local" | "remote_mount" | "sftp_native" | "none"
    drive_or_prefix: str  # 例如 "C:", "Z:", "sftp://"
    host: str = ""
    port: int = 22
    user: str = ""
    remote_root: str = "/"
    enabled: bool = True
    note: str = ""


DEFAULT_STORAGE_MAPPINGS: Dict[str, StorageMapping] = {
    "Z:": StorageMapping(
        backend="sftp_native",
        drive_or_prefix="Z:",
        host="10.58.148.96",
        port=22,
        user="Zen",
        remote_root="/",
        enabled=False,
        note="RaiDrive SFTP mount",
    ),
}


def _query_windows_drive_type(drive_key: str) -> str:
    if os.name != "nt" or not drive_key:
        return "local"
    root = drive_key if drive_key.endswith("\\") else drive_key + "\\"
    drive_type = ctypes.windll.kernel32.GetDriveTypeW(root)
    if drive_type == 4:
        return "remote_mount"
    if drive_type == 3:
        return "local"
    return "local"


def resolve_storage_mapping(
    path: str,
    mappings: Optional[Dict[str, StorageMapping]] = None,
) -> StorageMapping:
    raw = (path or "").strip()
    if not raw:
        return StorageMapping(backend="none", drive_or_prefix="", enabled=False)

    lower = raw.lower()
    if lower.startswith("sftp://"):
        rest = raw[7:]
        host_port, _, rem_path = rest.partition("/")
        host, sep, port_str = host_port.partition(":")
        port = int(port_str) if (sep and port_str.isdigit()) else 22
        return StorageMapping(
            backend="sftp_native",
            drive_or_prefix="sftp://",
            host=host,
            port=port,
            remote_root="/" + rem_path.lstrip("/"),
            enabled=True,
            note="Explicit SFTP URI",
        )

    table = mappings if mappings is not None else DEFAULT_STORAGE_MAPPINGS
    norm = os.path.normpath(raw)
    drive, _ = os.path.splitdrive(norm)
    drive_key = drive.upper()

    if drive_key and drive_key in table:
        mapping = table[drive_key]
        if mapping.backend == "sftp_native" and mapping.enabled:
            return mapping
        actual_kind = _query_windows_drive_type(drive_key)
        return StorageMapping(
            backend=actual_kind,
            drive_or_prefix=drive_key,
            host=mapping.host,
            port=mapping.port,
            user=mapping.user,
            remote_root=mapping.remote_root,
            enabled=False,
            note=f"{mapping.note} (fallback to {actual_kind})",
        )

    actual_kind = _query_windows_drive_type(drive_key)
    return StorageMapping(
        backend=actual_kind,
        drive_or_prefix=drive_key or norm,
        enabled=(actual_kind == "local"),
        note="Auto-detected Windows drive type",
    )


def map_local_mount_to_remote_path(local_path: str, mapping: StorageMapping) -> str:
    norm = os.path.normpath(local_path)
    _, rel = os.path.splitdrive(norm)
    rel_posix = rel.lstrip("\\/").replace("\\", "/")
    root = (mapping.remote_root or "/").rstrip("/")
    if not root:
        root = "/"
    return f"{root}/{rel_posix}" if rel_posix else root


def classify_sftp_pair(
    src_map: StorageMapping,
    dst_map: Optional[StorageMapping],
) -> tuple[str, str]:
    src_is_sftp = src_map.backend == "sftp_native"
    dst_is_sftp = bool(dst_map and dst_map.backend == "sftp_native")

    if src_is_sftp and dst_is_sftp:
        same = (
            (src_map.host or "").strip().lower() == (dst_map.host or "").strip().lower()
            and int(src_map.port) == int(dst_map.port)
        )
        if same:
            return "same_host", "同主機 SFTP：建議遠端 rg 搜尋＋伺服器端複製/搬移"
        return "cross_host", "跨主機 SFTP：建議記憶體串流管線化搬移（避免落地本機）"

    if src_is_sftp or dst_is_sftp:
        return "one_side_sftp", "單端 SFTP：僅 SFTP 側套用映射，另一端維持既有讀寫"

    return "non_sftp", "非 SFTP：維持既有本機/掛載磁碟流程"