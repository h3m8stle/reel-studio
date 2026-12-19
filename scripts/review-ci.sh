#!/usr/bin/env bash
set -euo pipefail

block() {
  printf 'CI blocked: %s\n' "$*" >&2
  exit 1
}

usage='Usage: review-ci.sh ready <PR> <reviewed-base> <reviewed-head> | verify <PR> <base> <head> <ready-actor-id> <test-merge-sha>'
case ${1:-} in
  ready) [[ $# == 4 ]] || block "$usage" ;;
  verify) [[ $# == 6 && $5 =~ ^[1-9][0-9]*$ && $6 =~ ^[0-9a-f]{40}$ ]] || block "$usage" ;;
  *) block "$usage" ;;
esac
mode=$1 pr=$2 base=$3 head=$4
[[ $pr =~ ^[1-9][0-9]*$ && $base =~ ^[0-9a-f]{40}$ && $head =~ ^[0-9a-f]{40}$ ]] \
  || block "$usage"
repo=${GITHUB_REPOSITORY:-$(gh repo view --json nameWithOwner --jq .nameWithOwner)}
[[ $repo =~ ^[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_.][a-zA-Z0-9_.-]*$ &&
   ${repo#*/} != . && ${repo#*/} != .. ]] || block 'Invalid GitHub repository.'
context='reel/review-ok'

query='query($owner: String!, $name: String!, $pr: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    ref(qualifiedName: "refs/heads/main") { target { oid } }
    pullRequest(number: $pr) {
      state isDraft baseRefName baseRefOid headRefOid reviewDecision
      latestOpinionatedReviews(first: 100, writersOnly: true) {
        nodes { state }
        pageInfo { hasNextPage }
      }
      reviewThreads(first: 100, after: $endCursor) {
        nodes { isResolved }
        pageInfo { hasNextPage endCursor }
      }
      timelineItems(last: 1, itemTypes: [CONVERT_TO_DRAFT_EVENT]) {
        nodes { ... on ConvertToDraftEvent { id } }
      }
    }
  }
}'
snapshot=$(gh api graphql --paginate --slurp -f "owner=${repo%/*}" -f "name=${repo#*/}" \
  -F "pr=$pr" -f "query=$query") || block 'Could not read PR state, current main, and reviews.'
# The latest conversion to draft invalidates an earlier Ready signal even when no commit changed.
draft_cycle=$(jq -er --arg base "$base" --arg head "$head" --arg mode "$mode" '
  def cycle: .timelineItems.nodes[0].id // "initial";
  (.[0].data.repository.pullRequest | cycle) as $cycle |
  select(
    length > 0 and .[-1].data.repository.pullRequest.reviewThreads.pageInfo.hasNextPage == false and
    all(.[]; (.errors // []) == [] and (.data.repository |
      .ref.target.oid == $base and (.pullRequest |
        .state == "OPEN" and .isDraft == ($mode == "ready") and .baseRefName == "main" and
        .baseRefOid == $base and .headRefOid == $head and .reviewDecision != "CHANGES_REQUESTED" and
        (.latestOpinionatedReviews.pageInfo.hasNextPage == false and
          (.latestOpinionatedReviews.nodes | type == "array" and
            all(.[]; .state != "CHANGES_REQUESTED"))) and
        (.reviewThreads.nodes | type == "array" and all(.[]; .isResolved == true)) and
        (.timelineItems.nodes | type == "array" and all(.[]; (.id | type == "string" and length > 0)))
        and cycle == $cycle)))
  ) | $cycle
' <<<"$snapshot") || block 'PR state, reviewed refs, current main, or review eligibility changed.'
reviewed="pr=$pr base=$base draft=$draft_cycle"

if [[ $mode == ready ]]; then
  # The coordinator supplies refs from a fresh independent review verdict.
  gh api --method POST "repos/$repo/statuses/$head" \
    -f state=success -f "context=$context" -f "description=$reviewed" >/dev/null
  gh pr ready "$pr" --repo "$repo"
  exit
fi

actor=$5 merge=$6
snapshot=$(gh api "repos/$repo/pulls/$pr") || block 'Could not read the live PR.'
jq -e --arg base "$base" --arg head "$head" --arg merge "$merge" '
  .state == "open" and .draft == false and .base.ref == "main" and
  .base.sha == $base and .head.sha == $head and .merge_commit_sha == $merge
' <<<"$snapshot" >/dev/null || block 'PR state, reviewed refs, or GitHub test merge changed.'

commit=$(gh api "repos/$repo/git/commits/$merge") || block 'Could not read the test merge commit.'
jq -e --arg base "$base" --arg head "$head" --arg merge "$merge" \
  '.sha == $merge and [.parents[].sha] == [$base, $head]' <<<"$commit" >/dev/null \
  || block 'The GitHub test merge does not contain the exact reviewed parents.'

statuses=$(gh api --paginate --slurp "repos/$repo/commits/$head/statuses?per_page=100") \
  || block 'Could not read the review status.'
# GitHub returns statuses newest first. Honor the latest for this context.
jq -e --arg ctx "$context" --arg reviewed "$reviewed" --arg actor "$actor" '
  first(.[][] | select(.context == $ctx)) |
  .state == "success" and .description == $reviewed and (.creator.id | tostring) == $actor
' <<<"$statuses" >/dev/null || block 'The Ready actor has not recorded review OK for these exact PR refs.'
printf 'Verified review OK for %s#%s at %s (base %s).\n' "$repo" "$pr" "$head" "$base"
