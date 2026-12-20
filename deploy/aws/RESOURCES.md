# FogRoute AWS resources (account 298451421450, ap-south-1) — TEMPORARY hackathon demo
Created 2026-12-20. IDs are in `ids.env`. Delete in this order (top to bottom). Nothing has been deleted yet.

| # | Resource | Purpose | Cleanup |
|---|---|---|---|
| 1 | ECS service `fogroute-backend` (cluster `fogroute`) | runs the backend task | `aws ecs update-service --cluster fogroute --service fogroute-backend --desired-count 0 --region ap-south-1` then `aws ecs delete-service --cluster fogroute --service fogroute-backend --force --region ap-south-1` |
| 2 | ALB `fogroute-alb` + its listener/rule | public entry to backend (~$23/mo) | `aws elbv2 delete-load-balancer --load-balancer-arn $ALB --region ap-south-1` |
| 3 | Target group `fogroute-tg` | ALB -> task | `aws elbv2 delete-target-group --target-group-arn $TG --region ap-south-1` (after ALB is gone) |
| 4 | Security groups `fogroute-task`, `fogroute-alb` | firewall | `aws ec2 delete-security-group --group-id $TASKSG --region ap-south-1`, then `$ALBSG` (wait ~1 min after ALB/task are gone) |
| 5 | ECS cluster `fogroute` | container cluster (free) | `aws ecs delete-cluster --cluster fogroute --region ap-south-1` |
| 6 | Task definition `fogroute-backend` (revision 1: `v2-s3data` + `india-northern`, kept for rollback; revision 2: `v3-india-fog` + `india`, live since 2026-12-20 11:15 UTC) | task config (free) | `aws ecs deregister-task-definition --task-definition fogroute-backend:<revision> --region ap-south-1` for each revision |
| 7 | Log group `/ecs/fogroute-backend` (7-day retention) | logs | `aws logs delete-log-group --log-group-name /ecs/fogroute-backend --region ap-south-1` |
| 8 | IAM roles `fogroute-ecs-execution`, `fogroute-ecs-task` | ECS permissions (free) | `aws iam detach-role-policy --role-name fogroute-ecs-execution --policy-arn arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy`; `aws iam delete-role --role-name fogroute-ecs-execution`; `aws iam delete-role-policy --role-name fogroute-ecs-task --policy-name fogroute-data-read`; `aws iam delete-role --role-name fogroute-ecs-task` |
| 9 | S3 `fogroute-data-298451421450-aps1` (~1.55 GB: `stores/india-northern.v2.sqlite` 195 MB, `stores/india.v2.sqlite` 1.27 GB added 2026-12-20, observations 86 MB) | runtime data (~$0.04/mo) | `aws s3 rb s3://fogroute-data-298451421450-aps1 --force` |
| 10 | S3 `fogroute-web-298451421450-aps1` (3 MB) | frontend files for the abandoned CloudFront plan: UNUSED now (Vercel serves the frontend) | `aws s3 rb s3://fogroute-web-298451421450-aps1 --force` |
| 11 | CloudFront OAC `fogroute-web-oac` (EUTZOWHF505AY) | S3 access for CloudFront (free): UNUSED now | `aws cloudfront delete-origin-access-control --id EUTZOWHF505AY --if-match <ETag from get-origin-access-control>` |
| 12 | ECR repo `fogroute-backend` (tags latest, v2-s3data, v3-india-fog added 2026-12-20) | images (~$0.13/mo) | `aws ecr delete-repository --repository-name fogroute-backend --force --region ap-south-1` |
| 13 | CloudFront distribution | NOT CREATED: blocked, account needs verification; replaced by Vercel | — |

Service settings changed 2026-12-20 (free): deployment circuit breaker with rollback on, health-check grace period 150 → 300 s.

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
