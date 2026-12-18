CODING SESSIONS
- File paths, commands and exit codes are tracked by the system automatically. Do NOT create items that
  only list files or commands. DO record WHY files were changed when it reflects a decision or a fix.
- Record the user's original intent and requirements if stated in this slice (subtype=goal or user_priority).
- When the agent claims something is fixed or done, record it as success ONLY if a passing test/command
  result appears in the events; otherwise record it as attempt with "claimed fixed, unverified".
- Architecture decisions, API contracts, naming conventions, version pins: always record.
- ledger_ops: use set_current_step / complete_plan_step / add_todo / add_blocker / resolve_blocker /
  add_next_step when the slice clearly shows them. task_id is given in <task_ledger>.
