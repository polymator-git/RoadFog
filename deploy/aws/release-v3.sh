#!/bin/sh
# Switch the running ECS service to image v3-india-fog with the all-India road
# store (FOGROUTE_STORES=india). Creates no AWS resources: it registers a new
# revision of the existing task definition and rolls the existing service.
#
# Before: s3://fogroute-data-298451421450-aps1/stores/india.v2.sqlite (1.27 GB,
# sha256 1420d9cd...1633) and ECR fogroute-backend:v3-india-fog are uploaded.
#
# Rollback: aws ecs update-service --cluster fogroute --service fogroute-backend \
#   --task-definition <revision printed as "previous"> --region ap-south-1
set -eu
REGION=ap-south-1
CLUSTER=fogroute
SERVICE=fogroute-backend
IMAGE=298451421450.dkr.ecr.ap-south-1.amazonaws.com/fogroute-backend:v3-india-fog
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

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

next=$(aws ecs register-task-definition --cli-input-json "file://$WORK/next.json" --region $REGION \
  --query 'taskDefinition.taskDefinitionArn' --output text)
echo "next: $next"
aws ecs update-service --cluster $CLUSTER --service $SERVICE --task-definition "$next" --region $REGION \
  --query 'service.deployments[0].[status,rolloutState]' --output text
echo "waiting for the service to be stable (the old task serves until the new one is healthy)..."
aws ecs wait services-stable --cluster $CLUSTER --services $SERVICE --region $REGION
aws ecs describe-services --cluster $CLUSTER --services $SERVICE --region $REGION \
  --query 'services[0].[taskDefinition,runningCount,deployments[0].rolloutState]' --output text
