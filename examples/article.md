# Troubleshoot a delayed backup

This fictional example shows how to document a backup that finished after its maintenance window.

| Field | Value |
| --- | --- |
| Component | Backup worker |
| Publication date | {{publish_date}} |

## Symptoms

The daily backup finished 20 minutes late. The next backup had not started.

## Investigation

1. Compare the start and end times in the job history.
2. Check whether a previous job overlapped with the maintenance window.

The example logs use `scheduled` and `finished` markers.

```text
02:00 scheduled backup
02:05   waiting for previous job
02:40 finished backup
```

## Resolution

Move the maintenance window and verify that the next backup completes on schedule. Follow your team's [backup runbook](https://example.org/backup-runbook) for approval and rollback.
