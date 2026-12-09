#!/usr/bin/env bash
# One-time Google Cloud setup for the G5 U1 daily shadow job in Tokyo (Decision 0046, 0047, 0048).
# Run it in Cloud Shell as the project owner AFTER PR #51 merges into main:
#
#   curl -fsSLo sqp-shadow.sh https://raw.githubusercontent.com/zhihong1357/self-quant-pro/main/scripts/gcp/setup-shadow-u1.sh && bash sqp-shadow.sh PROJECT_ID
#
# What it creates (all zero-key, append-only storage, Rule 10 production-gated deploys):
# 1. Service account `sqp-shadow-u1` with ONLY objectCreator + objectViewer on the bucket
#    (cannot delete or overwrite any data or shadow record).
# 2. Dedicated Workload Identity provider `self-quant-pro-prod` requiring GitHub OIDC
#    claim `assertion.environment == 'production'` + narrow `g5-shadow-deployer` SA
#    (can ONLY update the `sqp-shadow-u1` Cloud Run job, cannot touch storage or delete anything).
# 3. Cloud Run job `sqp-shadow-u1` in `asia-northeast1` (Tokyo) using stock python:3.12-slim
#    + `scripts/shadow/bootstrap.py` (which fails closed until `SQP_DEPLOY_COMMIT` is pinned
#    by `.github/workflows/deploy-g5-shadow.yml` after owner approval in `production`).
# 4. Cloud Scheduler job `sqp-shadow-u1-daily` running daily at 00:05 UTC (4 min after
#    the frozen T-0006 weekly rebalance timestamp 00:01 UTC).
#
# Safe to re-run: existing resources are updated in place.
set -euo pipefail

readonly REPO_ID="1468841217"  # zhihong1357/self-quant-pro
readonly OWNER_ID="265740839"  # zhihong1357
readonly REGION="asia-northeast1"
readonly JOB="sqp-shadow-u1"
readonly SCHEDULER_JOB="sqp-shadow-u1-daily"
readonly SCHEDULE="5 0 * * *" # Daily 00:05 UTC (4 min after 00:01 UTC frozen rebalance)
# Immutable digest pin for docker.io/library/python:3.12-slim (verified 2026-12-09 UTC, Decision 0051 / N4).
readonly IMAGE="docker.io/library/python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
readonly BOOTSTRAP_PREFIX="https://raw.githubusercontent.com/zhihong1357/self-quant-pro/"
readonly BOOTSTRAP_SUFFIX="/scripts/shadow/bootstrap.py"
# Fail-closed inline loader: verifies SQP_DEPLOY_COMMIT is a 40-char lowercase hex SHA and
# fetches scripts/shadow/bootstrap.py from that exact approved commit (never floating main).
readonly CODE="import os,re,sys,urllib.request as u;s=os.environ.get('SQP_DEPLOY_COMMIT','').strip();re.fullmatch(r'[0-9a-f]{40}',s) or sys.exit('missing or invalid SQP_DEPLOY_COMMIT');exec(u.urlopen('${BOOTSTRAP_PREFIX}'+s+'${BOOTSTRAP_SUFFIX}').read())"
readonly SA_NAME="sqp-shadow-u1"
readonly DEPLOYER_SA_NAME="g5-shadow-deployer"
readonly POOL="github"
readonly PROD_PROVIDER="self-quant-pro-prod"
readonly ISSUER="https://token.actions.githubusercontent.com"
readonly PROD_MAPPING="google.subject=assertion.sub,attribute.repository_id=assertion.repository_id,attribute.repository_owner_id=assertion.repository_owner_id,attribute.ref=assertion.ref,attribute.event_name=assertion.event_name,attribute.sqp_prod_env=assertion.environment"
readonly PROD_CONDITION="assertion.repository_owner_id == '${OWNER_ID}' && assertion.repository_id == '${REPO_ID}' && assertion.ref == 'refs/heads/main' && assertion.event_name == 'workflow_dispatch' && assertion.environment == 'production'"

say() { printf '\n== %s\n' "$*"; }
fail() {
  printf '\n出错：%s\n' "$*" >&2
  exit 1
}

PROJECT_ID="${1:-${GOOGLE_CLOUD_PROJECT:-}}"
MODE="${2:-setup}"
[[ -n "$PROJECT_ID" ]] || fail "没有项目 ID。用法：在命令最后加上你的项目 ID。"
[[ "$PROJECT_ID" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] ||
  fail "「${PROJECT_ID}」不像项目 ID（小写字母、数字、连字符，6–30 个字符）。"
readonly BUCKET="${PROJECT_ID}-sqp-data"
readonly SA="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
readonly DEPLOYER_SA="${DEPLOYER_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
readonly LOG_FILTER="resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"${JOB}\""

if [[ "$MODE" == "logs" ]]; then
  say "最近一次 G5 影子作业的日志（最后 40 行）"
  gcloud logging read "$LOG_FILTER" --project="$PROJECT_ID" --freshness="2d" \
    --limit=40 --format='value(textPayload)' | tac
  exit 0
fi
[[ "$MODE" == "setup" ]] || fail "第二个参数只能不写，或者写 logs。"

PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')" ||
  fail "找不到项目 ${PROJECT_ID}，或者当前账号没有权限。"
readonly PROJECT_NUMBER

printf '\n将在谷歌云项目 %s 东京区（%s）建 G5 每日影子作业与 production 审批部署通道。\n' "$PROJECT_ID" "$REGION"
printf '只读公开行情、只增写私有存储桶，零账号、零密钥、零下单接口。\n'
read -r -p '确认无误请输入 yes 回车：' answer
[[ "$answer" == "yes" ]] || fail "已取消，什么都没改。"

say "启用 Cloud Run 和 Cloud Scheduler"
gcloud services enable run.googleapis.com cloudscheduler.googleapis.com iam.googleapis.com \
  --project="$PROJECT_ID"

say "检查存储桶 gs://${BUCKET}"
gcloud storage buckets describe "gs://${BUCKET}" --project="$PROJECT_ID" >/dev/null 2>&1 ||
  fail "找不到存储桶 gs://${BUCKET}。请确认项目 ID 与 G1 设置一致。"
echo "在。"

say "创建影子作业身份 ${SA}（仅限影子前缀新建 + 只读存储桶）"
if gcloud iam service-accounts describe "$SA" --project="$PROJECT_ID" >/dev/null 2>&1; then
  echo "已存在，保留。"
else
  gcloud iam service-accounts create "$SA_NAME" --project="$PROJECT_ID" \
    --display-name="G5 U1 shadow runner (Decision 0048)"
  sleep 15
fi
# N5: Restrict objectCreator strictly to shadow prefixes (cannot pollute vision/trial/ledger prefixes).
# Add the conditional binding FIRST, then remove any legacy unconditional binding (zero permission gap),
# and verify via get-iam-policy that NO unconditional objectCreator binding remains (Decision 0052).
# objectViewer stays bucket-level because storage.objects.list (needed for the 4.5 GB cap) is
# bucket-level in GCS and cannot be filtered by resource.name.startsWith (Decision 0051).
readonly CREATOR_COND="resource.name.startsWith('projects/_/buckets/${BUCKET}/objects/raw/binance-api/um/shadow-') || resource.name.startsWith('projects/_/buckets/${BUCKET}/objects/manifests/binance-api/um/shadow-') || resource.name.startsWith('projects/_/buckets/${BUCKET}/objects/derived/shadow/u1-h0009/')"
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" \
  --member="serviceAccount:${SA}" --role="roles/storage.objectCreator" \
  --condition="expression=${CREATOR_COND},title=sqp-shadow-u1-write-prefixes,description=Restrict shadow writes to shadow prefixes only" >/dev/null
echo "已授予 roles/storage.objectCreator（仅限影子前缀）"
gcloud storage buckets remove-iam-policy-binding "gs://${BUCKET}" \
  --member="serviceAccount:${SA}" --role="roles/storage.objectCreator" \
  --condition=None >/dev/null 2>&1 || true
readonly N5_VERIFY_CODE="import json,sys;sa,want=sys.argv[1],sys.argv[2];bs=json.load(sys.stdin).get('bindings',[]);c=[b for b in bs if b.get('role')=='roles/storage.objectCreator' and sa in b.get('members',[])];uncond=[b for b in c if not (b.get('condition') or {}).get('expression')];cond=[b for b in c if (b.get('condition') or {}).get('expression')==want];(not uncond and bool(cond)) or sys.exit('N5 IAM 核验失败：仍存在无条件 objectCreator 绑定或缺少精确前缀条件')"
gcloud storage buckets get-iam-policy "gs://${BUCKET}" --format=json \
  | python3 -c "$N5_VERIFY_CODE" "serviceAccount:${SA}" "$CREATOR_COND" \
  || fail "N5 写前缀 IAM 核验失败：请检查 gs://${BUCKET} 的 objectCreator 绑定"
echo "已核验无遗留无条件 roles/storage.objectCreator 绑定（仅剩影子前缀条件）"
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" \
  --member="serviceAccount:${SA}" --role="roles/storage.objectViewer" >/dev/null
echo "已授予 roles/storage.objectViewer"

say "创建 production 部署专用身份 ${DEPLOYER_SA}（仅限更新 ${JOB}）"
if gcloud iam service-accounts describe "$DEPLOYER_SA" --project="$PROJECT_ID" >/dev/null 2>&1; then
  echo "已存在，保留。"
else
  gcloud iam service-accounts create "$DEPLOYER_SA_NAME" --project="$PROJECT_ID" \
    --display-name="G5 production deployer (Rule 10)"
  sleep 15
fi

say "创建生产环境 OIDC 提供方 ${PROD_PROVIDER}（硬件锁定 GitHub production 环境审批）"
PROD_STATE="$(gcloud iam workload-identity-pools providers describe "$PROD_PROVIDER" \
  --project="$PROJECT_ID" --location=global --workload-identity-pool="$POOL" \
  --format='value(state)' 2>/dev/null || true)"
if [[ "$PROD_STATE" == "DELETED" ]]; then
  gcloud iam workload-identity-pools providers undelete "$PROD_PROVIDER" \
    --project="$PROJECT_ID" --location=global --workload-identity-pool="$POOL"
  PROD_STATE="ACTIVE"
fi
if [[ "$PROD_STATE" == "ACTIVE" ]]; then
  gcloud iam workload-identity-pools providers update-oidc "$PROD_PROVIDER" \
    --project="$PROJECT_ID" --location=global --workload-identity-pool="$POOL" \
    --issuer-uri="$ISSUER" --attribute-mapping="$PROD_MAPPING" \
    --attribute-condition="$PROD_CONDITION"
else
  gcloud iam workload-identity-pools providers create-oidc "$PROD_PROVIDER" \
    --project="$PROJECT_ID" --location=global --workload-identity-pool="$POOL" \
    --display-name="self-quant-pro production" \
    --issuer-uri="$ISSUER" --attribute-mapping="$PROD_MAPPING" \
    --attribute-condition="$PROD_CONDITION"
fi

# Dedicated attribute `sqp_prod_env` is mapped ONLY on `self-quant-pro-prod` (N1).
readonly PROD_MEMBER="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL}/attribute.sqp_prod_env/production"
gcloud iam service-accounts add-iam-policy-binding "$DEPLOYER_SA" \
  --project="$PROJECT_ID" --member="$PROD_MEMBER" \
  --role="roles/iam.workloadIdentityUser" >/dev/null

say "建 Cloud Run 作业 ${JOB}（东京区，等待 production 审批钉死提交号）"
gcloud run jobs deploy "$JOB" --project="$PROJECT_ID" --region="$REGION" --image="$IMAGE" \
  --service-account="$SA" --command=python --args="^|^-c|${CODE}" \
  --tasks=1 --cpu=1 --memory=2Gi --task-timeout=1800s --max-retries=0 --quiet

say "授权 ${DEPLOYER_SA} 仅更新和运行 ${JOB}（不能删桶、不能碰别的服务）"
gcloud run jobs add-iam-policy-binding "$JOB" --project="$PROJECT_ID" --region="$REGION" \
  --member="serviceAccount:${DEPLOYER_SA}" --role="roles/run.developer" >/dev/null
gcloud iam service-accounts add-iam-policy-binding "$SA" --project="$PROJECT_ID" \
  --member="serviceAccount:${DEPLOYER_SA}" --role="roles/iam.serviceAccountUser" >/dev/null
gcloud run jobs add-iam-policy-binding "$JOB" --project="$PROJECT_ID" --region="$REGION" \
  --member="serviceAccount:${SA}" --role="roles/run.invoker" >/dev/null

say "建定时器 ${SCHEDULER_JOB}：每天 UTC 00:05（紧贴周三 00:01 调仓时点）"
readonly URI="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/${JOB}:run"
readonly SCOPE="https://www.googleapis.com/auth/cloud-platform"
if gcloud scheduler jobs describe "$SCHEDULER_JOB" --project="$PROJECT_ID" --location="$REGION" >/dev/null 2>&1; then
  verb=update
else
  verb=create
fi
gcloud scheduler jobs "$verb" http "$SCHEDULER_JOB" --project="$PROJECT_ID" --location="$REGION" \
  --schedule="$SCHEDULE" --time-zone="Etc/UTC" --uri="$URI" --http-method=POST \
  --oauth-service-account-email="$SA" --oauth-token-scope="$SCOPE" >/dev/null

say "全部建好！"
echo "下一步：在 GitHub 仓库 Settings -> Environments 新建 production 环境并把自己设为审批人，"
echo "然后在 Actions 里手动运行 deploy-g5-shadow 并点一次 Approve and deploy 即可开始 30 天计时。"
