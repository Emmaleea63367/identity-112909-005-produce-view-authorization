"""从独立验签的来源导出装载资料。

导出目录里的 ``public.pem`` 是演练工具生成、需通过独立渠道取得的来源公钥。
装载时在原始 UTF-8 JSON 字节上核对 Ed25519 签名，并检查信封里声明的来源与
记录标识；任何一项对不上都拒绝装载，视图定义因此不会建立在不可信资料之上。
"""

import base64
import json
import subprocess
import tempfile
from pathlib import Path

from .errors import VerifiedSourceError

RECORD_KEYS = {"source-policy", "workforce", "source-rows", "view-registry"}


def _openssl_verify(public_key, payload, signature):
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        payload_path = work / "payload"
        signature_path = work / "signature"
        payload_path.write_bytes(payload)
        signature_path.write_bytes(signature)
        result = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(public_key),
             "-rawin", "-in", str(payload_path), "-sigfile", str(signature_path)],
            capture_output=True,
        )
        return result.returncode == 0


def load_verified_record(record_path, public_key):
    envelope = json.loads(Path(record_path).read_text(encoding="utf-8"))
    try:
        payload = base64.b64decode(envelope["body_b64"], validate=True)
        signature = base64.b64decode(envelope["signature_b64"], validate=True)
    except (KeyError, ValueError) as exc:
        raise VerifiedSourceError(f"{record_path} 不是合法的来源信封") from exc
    if not _openssl_verify(public_key, payload, signature):
        raise VerifiedSourceError(f"{record_path} 验签失败")
    body = json.loads(payload.decode("utf-8"))
    expected_id = Path(record_path).stem
    if body.get("id") != expected_id:
        raise VerifiedSourceError(f"{record_path} 的记录标识与文件名不一致")
    return body


def build_sources_from_export(export_dir, trusted_keys):
    """验证导出目录并还原成与 data/sources.json 同构的资料对象。

    trusted_keys 可以是包含各来源 ``public.pem`` 的目录，也可以是
    ``{来源名: 公钥路径}`` 映射；来源名只用于核对，信任锚点是传入的公钥。
    """
    export_dir = Path(export_dir)
    if isinstance(trusted_keys, (str, Path)):
        key_root = Path(trusted_keys)
        key_map = {folder.name: folder / "public.pem"
                   for folder in key_root.iterdir() if folder.is_dir()}
    else:
        key_map = dict(trusted_keys)

    sources = {}
    for source_folder in sorted(path for path in export_dir.iterdir() if path.is_dir()):
        issuer = source_folder.name
        public_key = key_map.get(issuer)
        if public_key is None or not Path(public_key).exists():
            raise VerifiedSourceError(f"来源 {issuer} 缺少独立渠道的受信公钥")
        records = {}
        for record_path in sorted(source_folder.glob("*.json")):
            body = load_verified_record(record_path, public_key)
            if body.get("source") != issuer:
                raise VerifiedSourceError(
                    f"{record_path} 声明来源 {body.get('source')} 与目录 {issuer} 不符")
            records[body["id"]] = body["data"]
        sources[issuer] = records

    missing = RECORD_KEYS - set(sources)
    if missing:
        raise VerifiedSourceError(f"验签来源缺少必要记录：{sorted(missing)}")
    return sources


def load_verified_export(export_dir, trusted_keys):
    """便捷入口：验签后直接构造 :class:`ViewService`。"""
    from .service import ViewService

    sources = build_sources_from_export(export_dir, trusted_keys)
    return ViewService(sources)
