# FogRoute AWS resources (account 298451421450, ap-south-1) — TEMPORARY hackathon demo
Created 2026-12-20. IDs are in `ids.env`. Delete in this order (top to bottom). Nothing has been deleted yet.

| # | Resource | Purpose | Cleanup |
|---|---|---|---|
| 1 | ECS service `fogroute-backend` (cluster `fogroute`) | runs the backend task | `aws ecs update-service --cluster fogroute --service fogroute-backend --desired-count 0 --region ap-south-1` then `aws ecs delete-service --cluster fogroute --service fogroute-backend --force --region ap-south-1` |
| 2 | ALB `fogroute-alb` + its listener/rule | public entry to backend (~$23/mo) | `aws elbv2 delete-load-balancer --load-balancer-arn $ALB --region ap-south-1` |
| 3 | Target group `fogroute-tg` | ALB -> task | `aws elbv2 delete-target-group --target-group-arn $TG --region ap-south-1` (after ALB is gone) |
| 4 | Security groups `fogroute-task`, `fogroute-alb` | firewall | `aws ec2 delete-security-group --group-id $TASKSG --region ap-south-1`, then `$ALBSG` (wait ~1 min after ALB/task are gone) |
| 5 | ECS cluster `fogroute` | container cluster (free) | `aws ecs delete-cluster --cluster fogroute --region ap-south-1` |
| 6 | Task definition `fogroute-backend` (revision 1: `v2-s3data` + `india-northern`; revision 2: `v3-india-fog` + `india`, live 2026-12-20 11:15–15:15 UTC, kept as the rollback target; revision 3: `v4-nav-speeds` (commit `c42af05`) + `india`, live 2026-12-20 15:15–17:21 UTC, same backend code as revision 4; revision 4: `main-5a5f4cc` (commit `5a5f4cc` on `main`) + `india`, live since 2026-12-20 17:21 UTC) | task config (free) | `aws ecs deregister-task-definition --task-definition fogroute-backend:<revision> --region ap-south-1` for each revision |
| 7 | Log group `/ecs/fogroute-backend` (7-day retention) | logs | `aws logs delete-log-group --log-group-name /ecs/fogroute-backend --region ap-south-1` |
| 8 | IAM roles `fogroute-ecs-execution`, `fogroute-ecs-task` | ECS permissions (free) | `aws iam detach-role-policy --role-name fogroute-ecs-execution --policy-arn arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy`; `aws iam delete-role --role-name fogroute-ecs-execution`; `aws iam delete-role-policy --role-name fogroute-ecs-task --policy-name fogroute-data-read`; `aws iam delete-role --role-name fogroute-ecs-task` |
| 9 | S3 `fogroute-data-298451421450-aps1` (~1.55 GB: `stores/india-northern.v2.sqlite` 195 MB, `stores/india.v2.sqlite` 1.27 GB added 2026-12-20, observations 86 MB) | runtime data (~$0.04/mo) | `aws s3 rb s3://fogroute-data-298451421450-aps1 --force` |
| 10 | S3 `fogroute-web-298451421450-aps1` (3 MB) | frontend files for the abandoned CloudFront plan: UNUSED now (Vercel serves the frontend) | `aws s3 rb s3://fogroute-web-298451421450-aps1 --force` |
| 11 | CloudFront OAC `fogroute-web-oac` (EUTZOWHF505AY) | S3 access for CloudFront (free): UNUSED now | `aws cloudfront delete-origin-access-control --id EUTZOWHF505AY --if-match <ETag from get-origin-access-control>` |
| 12 | ECR repo `fogroute-backend` (tags latest, v2-s3data, v3-india-fog, v4-nav-speeds + c42af05 (one image), and main-5a5f4cc + 5a5f4cc (one image) added 2026-12-20) | images (~$0.13/mo) | `aws ecr delete-repository --repository-name fogroute-backend --force --region ap-south-1` |
| 13 | CloudFront distribution | NOT CREATED: blocked, account needs verification; replaced by Vercel | — |

Service settings changed 2026-12-20 (free): deployment circuit breaker with rollback on, health-check grace period 150 → 300 s.

Releases (each registers a new task-definition revision of the same service; no new resources):

| Date (UTC) | Revision | Image | Commit | Script | Frontend |
| --- | --- | --- | --- | --- | --- |
| 2026-12-20 11:15 | 2 | `v3-india-fog` | recorded in `3ddd2b2` | `release-v3.sh` | Vercel |
| 2026-12-20 15:15 | 3 | `v4-nav-speeds` (also tagged `c42af05`) | `c42af05` | `release-v4.sh` | Amplify job 3 (15:17 UTC) |
| 2026-12-20 17:21 | 4 | `main-5a5f4cc` (also tagged `5a5f4cc`) | `5a5f4cc` (`main`) | `release-v4.sh` with `TAG=main-5a5f4cc` | Amplify job 4 (17:22 UTC) |

Release 3 (`c42af05`): live GPS navigation, visibility-dependent speeds, trip-size limits.
The image was built for ARM64 from `git archive c42af05` and verified live: rollout completed
with one healthy task, no errors in the logs, API and browser checks passed. Roll back with
`aws ecs update-service --cluster fogroute --service fogroute-backend --task-definition fogroute-backend:2 --region ap-south-1`.
The new frontend has not been tested against the rev 2 backend: when rolling the backend back,
redeploy the frontend from `e72b669` too.

Production branch: `main`, from release 4 on. Release 4 deploys merge commit
`5a5f4ccf0b07aabcc8b340a57efec416f3b6840c` (`phase-3-aws-deploy` merged into `main`; it adds the
phone-map and README changes to release 3, and its backend code is identical to `c42af05`).
The image was built for ARM64 from `git archive 5a5f4cc` and rolled out with `release-v4.sh` with only
`TAG` changed; the frontend was built from a `git archive` of the same commit and uploaded with
`amplify-deploy.sh`. Verified 2026-12-20: the running task's image digest is the one tagged
`main-5a5f4cc` and its 90 source files match `main` (the rest of `backend/` is excluded by
`.dockerignore`); all 33 files served by Amplify are byte-identical to a fresh build of `main`;
requests go Amplify site → Lambda proxy → ALB → the one healthy rev 4 task. Roll back with
`aws ecs update-service --cluster fogroute --service fogroute-backend --task-definition fogroute-backend:3 --region ap-south-1`
(revision 3 runs identical backend code, so it serves the same API).

Pause without deleting: set the service desired-count to 0 (stops Fargate cost); the ALB still bills until deleted.
Origin secret (ALB header check) is kept outside the repo in `~/.fogroute-deploy/origin-secret`.

## Vercel (frontend + /api proxy) — added 2026-12-20

| Resource | Details | Cleanup |
|---|---|---|
| Vercel project `frontend` (team `goat-d91d`, Hobby, account `nikhilhanumanthu-7852`) | serves `frontend/dist`; `frontend/api/proxy.js` forwards `/api/*` to the ALB with `X-Origin-Verify`; region `bom1` | `cd frontend && npx vercel@latest project rm frontend` (or Vercel dashboard → Settings → Delete) |
| Production URL | https://frontend-ashy-psi-90.vercel.app | removed with the project |
| Env vars (production) | `FOGROUTE_ORIGIN_URL`, `FOGROUTE_ORIGIN_SECRET` (sensitive, from `~/.fogroute-deploy/origin-secret`) | removed with the project |

Redeploy: `sh deploy/vercel/deploy.sh` (sets env vars, checks the bundle has no secret, deploys, smoke-tests).
The Vercel→ALB hop is plain HTTP (the ALB has no TLS certificate), so the origin secret crosses the internet unencrypted between Vercel (Mumbai) and AWS (Mumbai). Acceptable for a demo; for production put a domain + ACM certificate on the ALB and switch `FOGROUTE_ORIGIN_URL` to https.

## AWS Amplify frontend + Lambda API proxy — added 2026-12-20 (primary frontend)

Created with the user's approval after comparing options (Amplify rewrites cannot add request
headers and need HTTPS origins; API Gateway caps requests at 30 s; a Lambda function URL allows 150 s).
Delete in this order:

| # | Resource | Purpose | Cleanup |
|---|---|---|---|
| A1 | Amplify app `fogroute` (`d3w0iakvp62v8t`), branch `phase-3-aws-deploy` (PRODUCTION), deployed by upload (no Git connection, so pushes deploy nothing); the branch name is kept from development, but its uploaded files are built from `main`: job 4 on 2026-12-20 serves commit `5a5f4cc` (`main`) | serves `frontend/dist` at https://phase-3-aws-deploy.d3w0iakvp62v8t.amplifyapp.com; SPA fallback rule (`amplify-rules.json`) and security headers (`amplify-headers.yml`); app env `VITE_API_BASE`, `AMPLIFY_MONOREPO_APP_ROOT=frontend` (no secrets) | `aws amplify delete-app --app-id d3w0iakvp62v8t --region ap-south-1` |
| A2 | Lambda function URL (auth NONE, CORS: the two Amplify origins only) + resource policy statements `public-url`, `public-url-invoke` | public HTTPS address of the proxy: https://yqwtzlfg7i53bzppko2t6fbu5y0zaaic.lambda-url.ap-south-1.on.aws | removed with the function |
| A3 | Lambda `fogroute-api-proxy` (Node 22, arm64, 256 MB, 150 s; code `deploy/aws/api-proxy/index.mjs`) | forwards `/api/*` to the ALB adding `X-Origin-Verify`; env `FOGROUTE_ORIGIN_URL`, `FOGROUTE_ORIGIN_SECRET` (encrypted at rest with the AWS-managed key) | `aws lambda delete-function --function-name fogroute-api-proxy --region ap-south-1` |
| A4 | Log group `/aws/lambda/fogroute-api-proxy` (14-day retention) | proxy logs | `aws logs delete-log-group --log-group-name /aws/lambda/fogroute-api-proxy --region ap-south-1` |
| A5 | IAM role `fogroute-api-proxy-role` (inline policy `write-own-logs`: only that log group) | Lambda execution role | `aws iam delete-role-policy --role-name fogroute-api-proxy-role --policy-name write-own-logs && aws iam delete-role --role-name fogroute-api-proxy-role` |

Cost: Lambda within the always-free allowance (1M requests, 400k GB-s a month); Amplify about $0.01
per build minute, $0.15/GB served, $0.023/GB stored: under $1 a month at demo traffic, covered by the
Free Plan credits ($100 left on 2026-12-20, plan ends 2027-06-20). Lambda concurrency on this account is 10.

Redeploy the frontend: `sh deploy/aws/amplify-deploy.sh` (build with the proxy address, check the
bundle for the secret, upload, smoke-test). Update the proxy code:
`cd deploy/aws/api-proxy && zip -q /tmp/p.zip index.mjs && aws lambda update-function-code --function-name fogroute-api-proxy --zip-file fileb:///tmp/p.zip --region ap-south-1`.
The Lambda→ALB hop is plain HTTP inside AWS's Mumbai region, as Vercel→ALB was.

Vercel above is kept unchanged as the rollback frontend until its removal is approved.
