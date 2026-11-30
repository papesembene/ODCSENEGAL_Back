"""Move interview assignments from the referential workspaces to the evaluations, for every workspace.

Usage:
    .venv/bin/python migrate_interview_assignments.py

Safe to run several times: workspaces already converted are skipped. Workspaces are also converted
automatically the first time they are opened, so running this script is optional; it is useful before a
deployment to convert everything at once (and to create the new indexes first).
"""

from app import create_app
from app.models.interview import InterviewCampaign
from app.services.interviews.assignments import migrate_workspace
from app.utils.fix_indexes import ensure_critical_indexes


def main():
    app = create_app()
    with app.app_context():
        ensure_critical_indexes()
        converted = [workspace.name for workspace in InterviewCampaign.objects(referential_key__ne=None) if migrate_workspace(workspace)]
        print(f"{len(converted)} référentiel(s) converti(s).")
        for name in converted:
            print(f"- {name}")


if __name__ == "__main__":
    main()
