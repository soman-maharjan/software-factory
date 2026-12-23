# Tool kit

Choose what suits the job and the machine: Node with TypeScript, or Python with only the packages it truly needs.

- One command to install, one to use. `--help` shows real examples. The common case needs no options.
- Errors say what went wrong and what to do next, and return a non-zero code. No stack traces for ordinary mistakes.
- Never damage the user's files: write to a new place, or ask with a flag. Handle empty, huge, odd and missing input,
  spaces and accents in names, and a cancelled run.
- Plain output by default and `--json` when other programs may read it. Respect pipes and `NO_COLOR`.
- Fast start. Test with real files, not only made-up ones.
