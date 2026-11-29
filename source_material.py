"""把本地演练资料导出为可独立验签的来源记录。"""
import argparse
import base64
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

CATALOG = Path(__file__).with_name("data") / "sources.json"


def load_sources():
    """打开来源清册，保留记录中的原始业务字段。"""
    return json.loads(CATALOG.read_text(encoding="utf-8"))


def openssl(*arguments):
    """执行本机 OpenSSL 操作。"""
    return subprocess.run(
        ["openssl", *map(str, arguments)], check=True, capture_output=True
    ).stdout


def slug(value):
    """限制来源标识在可安全作为单级目录名的范围内。"""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", value):
        raise ValueError("来源标识格式错误")
    return value


def export_sources(output):
    """为各来源生成独立演练密钥，只导出公钥与来源记录。"""
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory() as temp:
        work = Path(temp)
        for issuer, records in load_sources().items():
            folder = output / slug(issuer)
            folder.mkdir()
            secret = work / "signer.key"
            payload = work / "payload.json"
            openssl("genpkey", "-algorithm", "ED25519", "-out", secret)
            openssl("pkey", "-in", secret, "-pubout", "-out", folder / "public.pem")
            for record_id, data in records.items():
                body = json.dumps(
                    {"source": issuer, "id": record_id, "data": data},
                    ensure_ascii=False, separators=(",", ":"),
                ).encode("utf-8")
                payload.write_bytes(body)
                signature = openssl("pkeyutl", "-sign", "-inkey", secret, "-rawin", "-in", payload)
                envelope = {
                    "body_b64": base64.b64encode(body).decode("ascii"),
                    "signature_b64": base64.b64encode(signature).decode("ascii"),
                }
                (folder / f"{slug(record_id)}.json").write_text(
                    json.dumps(envelope, indent=2) + "\n", encoding="utf-8"
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="不存在的导出目录")
    args = parser.parse_args()
    export_sources(args.destination)
    print(f"已导出 {len(load_sources())} 组独立来源")
