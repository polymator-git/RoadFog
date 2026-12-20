#!/bin/sh
# Switch the running ECS service to image v4-nav-speeds (commit c42af05: live
# GPS navigation, visibility-dependent speeds, trip-size limits), keeping the
# all-India road store (FOGROUTE_STORES=india). Used on 2026-12-20 to register
# task definition revision 3. Creates no AWS resources: it registers a new
# revision of the existing task definition and rolls the existing service. Only
# the image differs from the previous revision; roles, CPU, memory, environment
# and architecture are copied from it.
#
# Before: build the image from the committed code and push it, e.g.
#   git archive c42af05 backend | tar -x -C "$DIR"
#   cd "$DIR/backend" && docker buildx build --platform linux/arm64 \
#     -t $REPO:v4-nav-speeds -t $REPO:c42af05 --push .
# (after `aws ecr get-login-password | docker login --username AWS --password-stdin <registry>`).
# The script refuses to start if the tag is not in ECR.
#
# Rev 3 already runs this image: re-running would only register an identical
# revision and restart the task. To go back to the release before this one:
#   aws ecs update-service --cluster fogroute --service fogroute-backend \
#     --task-definition fogroute-backend:2 --region ap-south-1
#
# Safety: the old task keeps serving until a new one passes the load balancer's
# health check (minimumHealthyPercent 100). The deployment circuit breaker is
# turned on with rollback, so ECS itself returns to the previous revision if new
# tasks keep failing; if the service is still not stable when the wait ends,
# this script rolls back explicitly. Manual rollback at any time:
#   aws ecs update-service --cluster fogroute --service fogroute-backend \
#     --task-definition <revision printed as "previous"> --region ap-south-1
#
# DRY_RUN=1 prints the task definition it would register and changes nothing.
set -eu
REGION=ap-south-1
CLUSTER=fogroute
SERVICE=fogroute-backend
TAG=v4-nav-speeds
IMAGE=298451421450.dkr.ecr.ap-south-1.amazonaws.com/fogroute-backend:$TAG
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

if ! aws ecr describe-images --repository-name fogroute-backend --image-ids imageTag=$TAG --region $REGION \
    --query 'imageDetails[0].imagePushedAt' --output text >/dev/null 2>&1; then
  echo "image $IMAGE is not in ECR: build and push it first; nothing changed" >&2
  exit 1
fi

previous=$(aws ecs describe-services --cluster $CLUSTER --services $SERVICE --region $REGION \
  --query 'services[0].taskDefinition' --output text)
echo "previous: $previous"

aws ecs describe-task-definition --task-definition "$previous" --region $REGION --query taskDefinition > "$WORK/current.json"
python3 - "$WORK/current.json" "$WORK/next.json" "$IMAGE" <<'EOF'
import json, sys
src, dst, image = sys.argv[1:]
d = json.load(open(src))
keep = ("family", "taskRoleArn", "executionRoleArn", "networkMode", "containerDefinitions", "volumes",
        "placementConstraints", "requiresCompatibilities", "cpu", "memory", "runtimePlatform", "ephemeralStorage")
d = {k: v for k, v in d.items() if k in keep and v not in (None, [], {})}
c = d["containerDefinitions"][0]
c["image"] = image
env = {e["name"]: e["value"] for e in c.get("environment", [])}
env["FOGROUTE_STORES"] = "india"
c["environment"] = [{"name": k, "value": v} for k, v in sorted(env.items())]
# 1.27 GB to download before the API starts (~15-40 s in region); leave room.
c["healthCheck"]["startPeriod"] = 240
json.dump(d, open(dst, "w"), indent=2)
print("cpu", d["cpu"], "memory", d["memory"], "env", sorted(env))
EOF

if [ "${DRY_RUN:-0}" = 1 ]; then
  cat "$WORK/next.json"
  echo "dry run: nothing registered or changed"
  exit 0
fi

next=$(aws ecs register-task-definition --cli-input-json "file://$WORK/next.json" --region $REGION \
  --query 'taskDefinition.taskDefinitionArn' --output text)
echo "next: $next"
# Free settings: rollback on repeated failure, and time for the 1.27 GB download.
aws ecs update-service --cluster $CLUSTER --service $SERVICE --task-definition "$next" --region $REGION \
  --deployment-configuration 'deploymentCircuitBreaker={enable=true,rollback=true},maximumPercent=200,minimumHealthyPercent=100' \
  --health-check-grace-period-seconds 300 \
  --query 'service.deployments[0].[status,rolloutState]' --output text
echo "waiting for the service to be stable (the old task serves until the new one is healthy)..."
if ! aws ecs wait services-stable --cluster $CLUSTER --services $SERVICE --region $REGION; then
  echo "NOT STABLE: rolling back to $previous" >&2
  aws ecs update-service --cluster $CLUSTER --service $SERVICE --task-definition "$previous" --region $REGION \
    --query 'service.deployments[0].[status,rolloutState]' --output text
  aws ecs wait services-stable --cluster $CLUSTER --services $SERVICE --region $REGION || true
  exit 1
fi
state=$(aws ecs describe-services --cluster $CLUSTER --services $SERVICE --region $REGION \
  --query 'services[0].[taskDefinition,deployments[0].rolloutState]' --output text)
case "$state" in
  "$next"*COMPLETED*) ;;
  *) echo "deployment did not complete on $next (now: $state); ECS rolled back or is rolling back" >&2; exit 1 ;;
esac
aws ecs describe-services --cluster $CLUSTER --services $SERVICE --region $REGION \
  --query 'services[0].[taskDefinition,runningCount,deployments[0].rolloutState]' --output text
