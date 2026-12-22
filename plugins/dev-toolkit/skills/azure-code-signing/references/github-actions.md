# GitHub Actions のリリースで署名する

署名アカウントと証明書プロファイルがあること (SKILL.md の «組織の準備») が前提。

## 形

```
plan ─ build（未署名の中身を作る）─ sign-windows（署名して包む）─ verify-windows（入れて確かめる）─ release（下書き）
                                     └ environment: release と id-token: write はここだけ
```

崩さない決まり:

1. **長期の鍵を置かない**。GitHub が実行ごとに出す短命のトークン (OIDC) を、Azure のユーザー割り当てマネージド ID が受け取る
2. ID は**リポジトリごとに 1 つ**。ロールは証明書プロファイル 1 つに対する Signer だけ
3. `id-token: write` と `environment` は `sign-windows` だけ。他社の action や依存が動く build には渡さず、未署名の中身を
   artifact で受け取る
4. **environment の保護が、誰が署名できるかを決める唯一の関門**。subject にはタグや枝の名前が入らないので、
   承認者・タグと枝の制限・管理者の素通り不可を付けてから secrets を入れる
5. ID 類は variables でなく secrets に置く (公開リポジトリの実行ログは誰でも読める)
6. action はコミットに、dlib は版と SHA-512 に固定する
7. 本家のタグでは、署名か検証に失敗したら Release を作らない。フォークは未署名のままビルドが通るようにする
8. 検証は、署名の権限の無い別のジョブで行う

**残る弱点**: 署名のジョブは build の成果物を信じる。build で動くものが中身を書き換えれば、それに署名してしまう。

非公開リポジトリでは、GitHub の契約によって environment の承認者などが使えないことがある。先に確かめ、
使えなければ関門をどうするかをユーザと決める。

## 準備 (リポジトリごとに一度。PowerShell)

どれも外部の設定を変えるので、実行前にユーザの了解を取る。承認者を誰にするかも聞く。

```powershell
$owner = "<組織かユーザー>"; $repo = "<リポジトリ>"; $rg = "<リソースグループ>"; $loc = "japaneast"
$account = "<アカウント名>"; $profileName = "<プロファイル名>"; $id = "id-sign-$repo"
```

### 1. Azure

```powershell
az provider register --namespace Microsoft.ManagedIdentity --wait      # サブスクリプションで一度だけ
az identity create -g $rg -n $id -l $loc

$prefix = (gh api "repos/$owner/$repo/actions/oidc/customization/sub" | ConvertFrom-Json).sub_claim_prefix
if (-not $prefix) { $prefix = "repo:$owner/$repo" }                    # 古いリポジトリは番号の付かない形
$prefix
az identity federated-credential create -g $rg --identity-name $id -n github-release `
  --issuer "https://token.actions.githubusercontent.com" `
  --subject "${prefix}:environment:release" --audiences "api://AzureADTokenExchange"

$principal = az identity show -g $rg -n $id --query principalId -o tsv
$rgId      = az group show -n $rg --query id -o tsv
$scope     = "$rgId/providers/Microsoft.CodeSigning/codeSigningAccounts/$account/certificateProfiles/$profileName"
az role assignment create --assignee-object-id $principal --assignee-principal-type ServicePrincipal `
  --role "Artifact Signing Certificate Profile Signer" --scope $scope
```

subject は大文字小文字まで完全に一致しないと通らない。`repo:<組織>@<番号>/<リポジトリ>@<番号>` の形になることがあるので、
手で組み立てずに API の値を使う。

### 2. GitHub の environment (守りを付けてから secrets)

```powershell
$reviewers = "<承認者1>", "<承認者2>" | ForEach-Object { @{ type = "User"; id = [int](gh api "users/$_" --jq .id) } }
@{ prevent_self_review = $false; can_admins_bypass = $false; reviewers = @($reviewers)
   deployment_branch_policy = @{ protected_branches = $false; custom_branch_policies = $true } } |
  ConvertTo-Json -Depth 4 | gh api -X PUT "repos/$owner/$repo/environments/release" --input -
gh api -X POST "repos/$owner/$repo/environments/release/deployment-branch-policies" -f name="v*" -f type=tag
gh api -X POST "repos/$owner/$repo/environments/release/deployment-branch-policies" -f name=main -f type=branch

az account show --query tenantId -o tsv | gh secret set AZURE_TENANT_ID --env release -R "$owner/$repo"
az account show --query id -o tsv       | gh secret set AZURE_SUBSCRIPTION_ID --env release -R "$owner/$repo"
az identity show -g $rg -n $id --query clientId -o tsv | gh secret set AZURE_CLIENT_ID --env release -R "$owner/$repo"
```

最初の PUT の出力で `can_admins_bypass` が `false` かを見る。違えば画面 (Settings → Environments → release) で外す。
存在しない environment を workflow が指すと、GitHub は**守りの無いものを黙って作る**。消したら作り直すまでタグを push しない。

## workflow

`scripts/sign_windows.py` を対象のリポジトリの `tools/` に写して使う。`<...>` と版の求め方・包み方は対象に合わせる。
`uses:` の `<SHA>` は、使う版のコミット (40 桁) に置き換える。

```yaml
permissions:
  contents: read

jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      version: ${{ steps.plan.outputs.version }}
      sign: ${{ steps.plan.outputs.sign }}
    steps:
      - id: plan
        env:
          INPUT_SIGN: ${{ inputs.sign }}       # workflow_dispatch の boolean 入力（既定 false）
        run: |
          if [[ "$GITHUB_REF" == refs/tags/v* ]]; then v="${GITHUB_REF#refs/tags/v}"; else v="0.0.0-${GITHUB_SHA::7}"; fi
          # 版はコマンドに入るので、形を確かめてから使う（タグ名にシェルの記号を混ぜられないように）
          [[ "$v" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.]+)?$ ]] || { echo "::error::版の形が正しくない: $v"; exit 1; }
          sign=false
          if [[ "$GITHUB_REPOSITORY" == "<owner>/<repo>" && ( "$GITHUB_REF" == refs/tags/v* || "$INPUT_SIGN" == true ) ]]; then sign=true; fi
          { echo "version=$v"; echo "sign=$sign"; } >> "$GITHUB_OUTPUT"

  # build: 未署名の中身のフォルダを artifact «stage-windows» に上げる（承認を待つ間に消えないよう retention-days: 7）。
  #        未署名の配布物も上げるなら、release が拾わない名前にする

  sign-windows:
    if: needs.plan.outputs.sign == 'true'
    needs: [plan, build]
    runs-on: windows-latest
    timeout-minutes: 30
    environment: release
    permissions:
      contents: read
      id-token: write
    env:
      PYTHONUTF8: "1"
      ARTIFACT_SIGNING_PUBLISHER: <発行元 (証明書の CN)>
      ARTIFACT_SIGNING_ENDPOINT: https://<地域>.codesigning.azure.net
      ARTIFACT_SIGNING_ACCOUNT: <アカウント名>
      ARTIFACT_SIGNING_PROFILE: <プロファイル名>
    steps:
      - uses: actions/checkout@<SHA>
        with:
          persist-credentials: false
      - uses: actions/download-artifact@<SHA>
        with:
          name: stage-windows
          path: stage
      - name: signtool dlib
        shell: bash
        run: |
          dlib=$(python tools/sign_windows.py fetch-dlib "$RUNNER_TEMP/dlib")
          echo "ARTIFACT_SIGNING_DLIB=$dlib" >> "$GITHUB_ENV"
      - uses: azure/login@<SHA>
        with:
          client-id: ${{ secrets.AZURE_CLIENT_ID }}
          tenant-id: ${{ secrets.AZURE_TENANT_ID }}
          subscription-id: ${{ secrets.AZURE_SUBSCRIPTION_ID }}
      - name: Sign and package
        shell: bash
        run: |
          python tools/sign_windows.py sign stage/<app>.exe
          # ここで zip とインストーラを作り、インストーラにも署名する
      - uses: actions/upload-artifact@<SHA>
        with:
          name: signed-windows
          path: dist/
          if-no-files-found: error

  verify-windows:
    needs: [plan, sign-windows]
    runs-on: windows-latest
    env:
      PYTHONUTF8: "1"
      ARTIFACT_SIGNING_PUBLISHER: <発行元 (証明書の CN)>
    steps:
      - uses: actions/checkout@<SHA>
      - uses: actions/download-artifact@<SHA>
        with:
          name: signed-windows
          path: dist
      - shell: bash
        run: python tools/sign_windows.py verify dist/<app>-setup.exe
      # 続けて: 静かに入れる → 入った exe とアンインストーラを verify → 起動 → 消えるか

  release:
    # 本家のタグは検証まで通っていること。フォークは署名なしで作る
    if: >-
      !cancelled() && startsWith(github.ref, 'refs/tags/v') && needs.build.result == 'success' &&
      (needs.verify-windows.result == 'success' ||
       (github.repository != '<owner>/<repo>' && needs.plan.outputs.sign == 'false'))
    needs: [plan, build, verify-windows]
    runs-on: ubuntu-latest
    permissions:
      contents: write
    # Release は下書き (--draft) で作り、人が確かめて公開する
```

### Inno Setup

```
#ifdef SignWith
SignTool={#SignWith}
SignedUninstaller=yes
SignToolRetryCount=0
#endif
```

ISCC には `/DSignWith=ownsign` と、`sign_windows.inno_sign_tool("ownsign")` が返す `/Sownsign=...` を渡す
(`$q` は引用符、`$f` は署名するファイル。Python から `subprocess.run([...])` で呼ぶのが確実)。
署名のときだけ定義するので、手元での未署名のビルドはそのまま通る。

## 確かめ方

1. ふだんの確認は手元で行い、Actions の手動実行 (`sign=true`) は最後に 1 回
2. `main` に入れる前に作業の枝で試すなら、environment にその枝を一時的に許可し、**終わったら外す**
3. `sign-windows` を承認し、`verify-windows` まで緑かを見る
4. README の «署名していない» という記述を直す (どの版から署名が付くかも書く)

タグを push すると `sign-windows` は承認待ちで止まる。故障ではない。

| 症状 | 見るところ |
|---|---|
| `sign-windows` が始まらずに拒否される | environment の Deployment branches and tags に、そのタグ・枝が合っているか |
| `AADSTS700213` / `AADSTS7002138` など subject が合わない | フェデレーション資格情報の subject。エラーに出た値と比べる (改名・移管で変わる) |
| 署名が 403 | 付けた直後の反映待ち、ロールとその範囲、エンドポイントの地域、プロファイル名、本人確認の期限 |
| `SHA-512 が違う` | dlib のパッケージが想定と違う。中身を確かめるまでハッシュを書き換えない |

## 止める

| したいこと | 方法 |
|---|---|
| このリポジトリの署名を止める | `az identity federated-credential delete -g $rg --identity-name $id -n github-release` |
| すぐに確実に止める | 上に加えて `az role assignment delete --assignee $principal --scope $scope` |
| やめる | `az identity delete -g $rg -n $id` と、environment の削除 (workflow も直す) |
