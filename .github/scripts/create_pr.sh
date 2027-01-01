#!/bin/bash
#
# Create or update the PR for the weekly country package update.
#
# This script uses pr_body.md, which check_updates.py writes, as the body.
#
# Usage: ./create_pr.sh
#
# Environment variables:
#   GH_TOKEN - GitHub token for authentication (required)
#
set -e

BRANCH_NAME="bot/weekly-country-update"
PR_TITLE="Weekly country package update"

if [ ! -f "pr_body.md" ]; then
    echo "Error: pr_body.md not found"
    exit 1
fi

# Check if PR already exists
EXISTING_PR=$(gh pr list --head "$BRANCH_NAME" --json number --jq '.[0].number' 2>/dev/null || echo "")

if [ -n "$EXISTING_PR" ]; then
    echo "PR #$EXISTING_PR already exists, updating it"
    # Use REST API instead of gh pr edit to avoid GraphQL read:org scope requirement
    gh api --method PATCH "/repos/{owner}/{repo}/pulls/$EXISTING_PR" -F body=@pr_body.md
else
    echo "Creating new PR"
    gh pr create \
        --title "$PR_TITLE" \
        --body-file pr_body.md
fi
