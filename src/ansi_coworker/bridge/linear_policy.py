"""Constrain the hosted Linear MCP server to this installation's read workflow."""

from .read_policy import run


def allowed(name, args, request):
    if request.watched_repo:
        # A GitHub reviewer has no authority to query the Linear reader account.
        return False
    if name == "get_issue":
        return args.get("id") == request.issue
    if name == "list_comments":
        # The same endpoint can list comments on projects and other objects.
        return args.get("issueId") == request.issue and args.keys() <= {
            "issueId",
            "cursor",
            "limit",
            "orderBy",
        }
    if name in {"list_issues", "list_projects"}:
        return (
            args.get("team") == request.team
            and args.get("includeSubTeams", False) is False
        )
    if name == "list_documents":
        return args.get("teamId") == request.team
    # These tools have no team filter. The dedicated OAuth identity limits
    # which projects, documents and teams can be seen.
    return name in {"get_project", "get_document", "list_teams"}


def main():
    run("linear-reads", allowed)
