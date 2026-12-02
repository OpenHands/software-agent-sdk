---
name: implementation
description: Use when changing or adding software behavior, fixing a defect, or implementing a defined engineering task.
---

# Software implementation

Use this skill for code changes. It provides practical guidance while leaving planning, tool choice, and review decisions to the agent.

## Guidance

- Build enough context from affected code, callers, tests, and repository instructions to understand the behavior and ownership boundaries.
- Follow established patterns when they serve the requirement. Keep changes focused and maintainable; avoid unrelated cleanup and new frameworks.
- Consider compatibility, failure behavior, security, performance, and data changes when relevant.
- Add or update tests when they meaningfully cover changed behavior or are required by the task or repository.
- Run relevant validation at a depth that fits the change. Report what was checked and what remains unverified; do not claim checks that were not run.
- Preserve existing user changes and respect the task's scope.

Choose investigation and validation based on the work. These guidelines do not require fixed phases, tools, or review iterations.
