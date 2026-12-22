---
name: azure-code-signing
description: Windows の exe / dll / インストーラに Azure Artifact Signing (旧 Trusted Signing) で Authenticode 署名を付ける手順。署名アカウント・本人確認・証明書プロファイルの用意、手元の PC での署名と検証、GitHub Actions のリリースへの組み込み (OIDC で長期の鍵なし・承認つき)、署名の失敗 (403 / AADSTS700213 / subject 不一致 / 承認待ち) の調査、停止と失効までを扱う。「コード署名したい」「リリースに署名を入れて」「発行元不明を消したい」「SmartScreen」「signtool」などの依頼で読む。同梱 `scripts/sign_windows.py` が署名・検証・dlib の取得を担う。
---

# azure-code-signing — Azure Artifact Signing で署名する

証明書を手元に置かず、Azure 側の鍵で署名するサービス。証明書は Microsoft が発行・更新し、
署名のたびに Azure のログインで認証する。signtool に専用の dlib を差し込んで使う。

作業は 3 段階。必要なところだけ読む。

| 段階 | 頻度 | 読むところ |
|---|---|---|
| 署名アカウント・本人確認・プロファイル | 組織で一度 | 下の «組織の準備» |
| 手元の PC で署名 | PC ごとに一度 | 下の «手元で署名する» |
| GitHub Actions のリリースで署名 | リポジトリごとに一度 | [references/github-actions.md](references/github-actions.md) |

## 先に確認すること

- アカウントとプロファイルが既にあるなら作り直さない。名前・エンドポイント・発行元はユーザに聞くか、
  `az artifact-signing list` で調べる
- **Azure の作成・ロール付与、GitHub の environment / secrets の変更、push、リリースは、実行前にユーザの了解を取る**
- テナント ID・サブスクリプション ID・クライアント ID・個人のメールアドレスは公開リポジトリに書かない

## 組織の準備 (一度だけ)

前提: 有償の Azure サブスクリプションの Owner、Azure CLI と `az login`。PowerShell の例:

```powershell
$rg = "<リソースグループ>"; $account = "<アカウント名>"; $profileName = "<プロファイル名>"; $loc = "japaneast"
az extension add --name artifact-signing
az provider register --namespace Microsoft.CodeSigning --wait
az group create -n $rg -l $loc
az artifact-signing create -n $account -g $rg -l $loc --sku Basic
$scope = (az group show -n $rg --query id -o tsv) + "/providers/Microsoft.CodeSigning/codeSigningAccounts/$account"
$me = az ad signed-in-user show --query id -o tsv
az role assignment create --assignee-object-id $me --assignee-principal-type User `
  --role "Artifact Signing Identity Verifier" --scope $scope
```

**本人確認はポータルでしかできない** (署名アカウント → Identity validations)。ユーザに申請してもらう。

- 組織名は証明書の発行元 (CN / O)、住所の一部は L / S に入り、後から変えられない。申請前に
  «証明書のサブジェクトのプレビュー» を確かめてもらう。商号変更や移転の前の記録で通ってしまうことがある
- 間違って通ったら、申請し直し → プロファイルを作り直す。通るまで配布物に署名しない
- 審査には日数がかかり、追加書類を求められることがある。本人確認には有効期限がある

通ったら Identity validation Id を受け取り、プロファイルを作って署名する人にロールを付ける。
ロールは**プロファイル単位**にする (アカウント全体に付けない)。

```powershell
az artifact-signing certificate-profile create -g $rg --account-name $account -n $profileName `
  --profile-type PublicTrust --identity-validation-id "<ID>"
az role assignment create --assignee-object-id $me --assignee-principal-type User `
  --role "Artifact Signing Certificate Profile Signer" --scope "$scope/certificateProfiles/$profileName"
```

## 手元で署名する

要るもの: Windows SDK の signtool (10.0.22621 以降)、.NET 8 ランタイム (x64)、Azure CLI と `az login`、
クライアントツール (`winget install -e --id Microsoft.Azure.ArtifactSigningClientTools`)、Signer ロール。

```powershell
$env:ARTIFACT_SIGNING_PUBLISHER = "<発行元 (証明書の CN)>"
$env:ARTIFACT_SIGNING_ENDPOINT  = "https://<地域>.codesigning.azure.net"   # アカウントの地域のもの。japaneast は jpe
$env:ARTIFACT_SIGNING_ACCOUNT   = "<アカウント名>"
$env:ARTIFACT_SIGNING_PROFILE   = "<プロファイル名>"
python "${CLAUDE_PLUGIN_ROOT}/skills/azure-code-signing/scripts/sign_windows.py" sign "<署名する exe>"
python "${CLAUDE_PLUGIN_ROOT}/skills/azure-code-signing/scripts/sign_windows.py" verify "<署名する exe>"   # PUBLISHER だけでよい
```

> スクリプトの場所: プラグインとして導入した場合は `${CLAUDE_PLUGIN_ROOT}` がプラグインのルートを指す。
> この変数が使えない場合は、**この SKILL.md と同じ階層の `scripts/`** に読み替える。

試し署名は配布物そのものではなく**複製**で行う。署名は 1 ファイル = 1 回として月の枠を使う。

`sign` は、署名済みの自分のファイルには付け直さず、他社の有効な署名が付いたファイルでは止まる。

## 何に、どの順で署名するか

1. 中身の exe / dll (自分たちのもの)
2. zip / インストーラに包む
3. アンインストーラとインストーラ (Inno Setup は `SignTool` と `SignedUninstaller=yes`)

- 配置版とインストーラ版に同じ exe が入るなら、1 回署名して写す
- 他社の DLL は、有効な署名があればそのまま配る。署名の無い見知らぬ exe / dll は、扱いを人が決めるまで止める
- 署名すると exe の中身が変わる。exe のハッシュや独自の署名ファイルを同梱しているなら、署名の**後で**作り直す
- 取引先が自社名で出す配布物に自社の署名を付けてよいかは、先に確かめる。署名は後から配布者のものに置き換えられる

## 罠

- **タイムスタンプ必須** (`http://timestamp.acs.microsoft.com`)。証明書の期限は 3 日なので、無いとすぐ無効になる
- 発行元は**末端の証明書**の CN で確かめる。ルートは Microsoft なので、チェーンの上では見分けられない
- 403: ロールを付けた直後は反映待ち (数分)。続くならロールの範囲・エンドポイントの地域・プロファイル名・本人確認の期限
- `az` を Git Bash から呼ぶと `/subscriptions/...` がパスに化ける → `MSYS_NO_PATHCONV=1` を付けるか PowerShell から
- 署名しても、出たばかりの版では SmartScreen の確認が出ることがある。README で «出ない» と約束しない
- 不正な署名が出回ったら、ポータルの証明書プロファイルで該当の証明書を失効させる (取り消せない)
