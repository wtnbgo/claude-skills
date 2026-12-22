#!/usr/bin/env python3
"""
Windows の実行ファイルとインストーラに Azure Artifact Signing で署名し、確かめる。

    python tools/sign_windows.py fetch-dlib <フォルダ>     # signtool 用の dlib を NuGet から取る（版とハッシュを固定）
    python tools/sign_windows.py sign <ファイル>...        # 署名して、発行元とタイムスタンプを確かめる
    python tools/sign_windows.py verify <ファイル>...      # 確かめるだけ（Azure のログインは要らない）

CI で使うときは、このファイルを対象のリポジトリの tools/ などに写す。
準備と運用の手順は dev-toolkit の skill azure-code-signing（SKILL.md と references/github-actions.md）。

設定は環境変数で渡す:
    ARTIFACT_SIGNING_PUBLISHER  発行元（証明書の CN）。sign と verify で必須。これと違う署名は失敗にする
    ARTIFACT_SIGNING_ENDPOINT / ARTIFACT_SIGNING_ACCOUNT / ARTIFACT_SIGNING_PROFILE
                                署名アカウントと証明書プロファイル（sign で必須）
    ARTIFACT_SIGNING_METADATA   上の 3 つの代わりに、書いてある metadata.json を使うとき
    ARTIFACT_SIGNING_DLIB       Azure.CodeSigning.Dlib.dll の場所（無ければクライアントツールの既定の場所）
    SIGNTOOL                    signtool.exe の場所（無ければ Windows SDK の一番新しいもの）

認証は dlib が Azure CLI のログインを使う（CI では azure/login、手元では az login）。
署名は月あたりの回数に枠があるので、もう自分たちの署名が付いているファイルには付け直さない。

Copyright (c) 2026 wamsoft / MIT License
"""

import argparse
import base64
import glob
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

# signtool に差し込む dlib。版を上げるときは SHA-512（NuGet の packageHash。base64）も一緒に直す
DLIB_PACKAGE = "microsoft.artifactsigning.client"
DLIB_VERSION = "1.0.151"
DLIB_SHA512 = "BvPApD/Bxbzj2uf8qBYJ0wPoZYvAySHfrsIMZ2JkMQXy7NdTbQ81Gs71A0n/tOYOIWk3xpKY3YVZ1VtH0jcZhQ=="

# 証明書の期限は 3 日なので、タイムスタンプが無いとすぐ無効になる
TIMESTAMP_URL = "http://timestamp.acs.microsoft.com"
MIN_SDK = (10, 0, 22621)
ATTEMPTS = 3

# Azure CLI のログインだけを使う（ほかの認証を順に試して待たされたり、意図しない ID を拾ったりしないように）
EXCLUDE_CREDENTIALS = [
    "EnvironmentCredential", "WorkloadIdentityCredential", "ManagedIdentityCredential", "SharedTokenCacheCredential",
    "VisualStudioCredential", "VisualStudioCodeCredential", "AzurePowerShellCredential",
    "AzureDeveloperCliCredential", "InteractiveBrowserCredential",
]


def die(msg):
    print(f"sign: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def say(msg):
    print(f"sign: {msg}", flush=True)


def need_env(name):
    v = os.environ.get(name, "").strip()
    if not v:
        die(f"環境変数 {name} が無い")
    return v


# --------------------------------------------------------------------------------------------- 道具

def find_signtool():
    p = os.environ.get("SIGNTOOL")
    if p:
        return p if os.path.isfile(p) else die(f"SIGNTOOL の {p} が無い")
    found = []
    base = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    for exe in glob.glob(os.path.join(base, "Windows Kits", "10", "bin", "10.*", "x64", "signtool.exe")):
        ver = tuple(int(x) for x in exe.split(os.sep)[-3].split("."))
        if ver >= MIN_SDK:
            found.append((ver, exe))
    if not found:
        die("signtool.exe が無い（Windows SDK 10.0.22621 以降を入れる）")
    return max(found)[1]


def find_dlib():
    p = os.environ.get("ARTIFACT_SIGNING_DLIB")
    if not p:
        p = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "MicrosoftArtifactSigningClientTools",
                         "Azure.CodeSigning.Dlib.dll")
    if not os.path.isfile(p):
        die(f"{p} が無い（sign_windows.py fetch-dlib で取るか、ARTIFACT_SIGNING_DLIB で場所を渡す）")
    return p


def fetch_dlib(dest):
    """dlib を NuGet から取って dest に展開し、dll の場所を返す。ハッシュが違えば展開しない"""
    url = (f"https://api.nuget.org/v3-flatcontainer/{DLIB_PACKAGE}/{DLIB_VERSION}/"
           f"{DLIB_PACKAGE}.{DLIB_VERSION}.nupkg")
    for i in range(ATTEMPTS):
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                data = r.read()
            break
        except OSError as e:
            if i + 1 == ATTEMPTS:
                die(f"{url} を取れない: {e}")
            time.sleep(5 * (i + 1))
    got = base64.b64encode(hashlib.sha512(data).digest()).decode()
    if got != DLIB_SHA512:
        die(f"{DLIB_PACKAGE} {DLIB_VERSION} の SHA-512 が違う: {got}")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        z.extractall(dest)
    dll = os.path.join(os.path.abspath(dest), "bin", "x64", "Azure.CodeSigning.Dlib.dll")
    if not os.path.isfile(dll):
        die(f"パッケージの中に {dll} が無い")
    return dll


# --------------------------------------------------------------------------------------------- 確かめる

PS_SIGNATURE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$s = Get-AuthenticodeSignature -LiteralPath $env:SIGN_CHECK_FILE
$cn = ''
if ($s.SignerCertificate) { $cn = $s.SignerCertificate.GetNameInfo('SimpleName', $false) }
@{ status = "$($s.Status)"; publisher = $cn; timestamp = [bool]$s.TimeStamperCertificate } | ConvertTo-Json -Compress
"""


def signature(path):
    """{status, publisher, timestamp}。発行元は署名した証明書（チェーンの末端）の CN で見る。
    Azure の証明書もルートは Microsoft なので、チェーンの上の方では見分けられない"""
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}   # pwsh の値だと powershell.exe が迷う
    env["SIGN_CHECK_FILE"] = os.path.abspath(path)
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", PS_SIGNATURE],
                       capture_output=True, env=env)
    if r.returncode != 0:
        die(f"{path} の署名を調べられない: {r.stderr.decode('utf-8', 'replace').strip()}")
    return json.loads(r.stdout.decode("utf-8-sig"))


def verify(path, publisher):
    """発行元・タイムスタンプ・信頼の連鎖を確かめる。だめなら止まる"""
    s = signature(path)
    if s["status"] != "Valid":
        die(f"{path}: 署名が有効でない（{s['status']}）")
    if s["publisher"] != publisher:
        die(f"{path}: 発行元が違う（{s['publisher']}。期待は {publisher}）")
    if not s["timestamp"]:
        die(f"{path}: タイムスタンプが無い")
    # /pa: 配布物の既定の方針、/all: 付いている署名すべて、/tw: タイムスタンプが無ければ警告（終了コード 2）
    r = subprocess.run([find_signtool(), "verify", "/pa", "/all", "/tw", os.path.abspath(path)],
                       capture_output=True, text=True, errors="replace")
    if r.returncode != 0:
        die(f"{path}: signtool verify が失敗（{r.returncode}）\n{r.stdout}{r.stderr}")
    say(f"verified: {path}（{publisher}・タイムスタンプあり）")


# --------------------------------------------------------------------------------------------- 署名する

def write_metadata(folder):
    p = os.environ.get("ARTIFACT_SIGNING_METADATA")
    if p:
        return p if os.path.isfile(p) else die(f"ARTIFACT_SIGNING_METADATA の {p} が無い")
    meta = {
        "Endpoint": need_env("ARTIFACT_SIGNING_ENDPOINT"),
        "CodeSigningAccountName": need_env("ARTIFACT_SIGNING_ACCOUNT"),
        "CertificateProfileName": need_env("ARTIFACT_SIGNING_PROFILE"),
        "ExcludeCredentials": EXCLUDE_CREDENTIALS,
    }
    path = os.path.join(folder, "metadata.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(meta, f)
    return path


def sign(path, publisher):
    s = signature(path)
    if s["status"] == "Valid":
        if s["publisher"] != publisher:
            die(f"{path}: 他社（{s['publisher']}）の署名が付いている。付け替えない")
        say(f"already signed: {path}")
        verify(path, publisher)
        return
    if s["status"] != "NotSigned":
        die(f"{path}: 壊れた署名か、署名できないファイル（{s['status']}）")
    signtool, dlib = find_signtool(), find_dlib()
    with tempfile.TemporaryDirectory() as tmp:
        cmd = [signtool, "sign", "/fd", "SHA256", "/tr", TIMESTAMP_URL, "/td", "SHA256",
               "/dlib", dlib, "/dmdf", write_metadata(tmp), os.path.abspath(path)]
        for i in range(ATTEMPTS):
            r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
            if r.returncode == 0:
                break
            print(r.stdout + r.stderr, file=sys.stderr, flush=True)
            if i + 1 == ATTEMPTS:
                die(f"{path}: 署名に失敗（403 はロール・エンドポイント・プロファイル名・本人確認の期限を見る）")
            time.sleep(15 * (i + 1))
    verify(path, publisher)


def inno_sign_tool(name):
    """iscc に渡す Sign Tool の指定。$q は引用符、$f は署名するファイル（Inno Setup が置き換える）"""
    if re.search(r'[$"]', sys.executable + os.path.abspath(__file__)):
        die("python かリポジトリの場所に $ や引用符があり、Inno Setup に渡せない")
    return f"/S{name}=$q{sys.executable}$q $q{os.path.abspath(__file__)}$q sign $f"


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("fetch-dlib", help="dlib を取る（標準出力に dll の場所を書く）")
    p.add_argument("dest")
    for name in ("sign", "verify"):
        sub.add_parser(name).add_argument("files", nargs="+")
    args = ap.parse_args()
    if args.cmd == "fetch-dlib":
        print(fetch_dlib(args.dest))
        return
    publisher = need_env("ARTIFACT_SIGNING_PUBLISHER")
    for f in args.files:
        if not os.path.isfile(f):
            die(f"{f} が無い")
        (sign if args.cmd == "sign" else verify)(f, publisher)


if __name__ == "__main__":
    main()
