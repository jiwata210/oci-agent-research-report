"""OCIクライアントの認証方式を選ぶ（要約・執筆と検証で共用）。

OCI Functions上ではリソース・プリンシパル、それ以外では従来どおり
~/.oci/config を使う。トークンや鍵の中身はログに出さない。
"""
from __future__ import annotations

import os


def client_auth() -> dict:
    """OCIクライアントに渡す config（と signer）を返す。"""
    import oci  # 遅延import（テンプレート方式では不要なため）

    # OCI_RESOURCE_PRINCIPAL_VERSION はFunctionsの実行環境が設定する。
    # 失敗しても ~/.oci/config には切り替えず、例外を呼び出し側に渡す。
    if os.environ.get("OCI_RESOURCE_PRINCIPAL_VERSION"):
        return {"config": {},
                "signer": oci.auth.signers.get_resource_principals_signer()}
    return {"config": oci.config.from_file(
        os.environ.get("OCI_CONFIG_FILE", "~/.oci/config"),
        os.environ.get("OCI_PROFILE", "DEFAULT"))}
