## Local workflow engine API

You start a workflow by calling your only tool, `start_workflow`, with the arguments
`{"script": "<JavaScript source code>"}`. The engine runs that script in a sandbox and
returns the result to you as the tool result. Call `start_workflow` at most once for a
work request: after a run has started (or returned `ok: true`), further calls are refused.
If the script fails before any agent thread has started (for example a syntax error), the
tool result says `ok: false` with the error and you may correct the script and call
`start_workflow` again.

The script is the body of an async JavaScript function that receives one argument,
`step`. Write statements at the top level of the script (you may use `const`, `let`,
functions, loops, `await`, template literals and `return`). Only standard JavaScript
built-ins are available (`Promise`, `JSON`, `Math`, `Array`, `Object`, `Map`, `Set`,
`String`, `Number`, `Date`, `RegExp`, and so on). There is no `require`, `import`,
`process`, `fetch`, `fs`, `console` or `setTimeout`, and no file, network or process
access. The script cannot call a model or read files itself; only the agent threads
started with `step.agent` do that.

### `step.workflow({ name, description, phases })`

- `name`: short string; `description`: string.
- `phases`: array of phase objects `{ title, detail?, run }`, where `run` is
  `async (step, prevResults) => { ... }`.
- Phases run one after another, in order. For the first phase `prevResults` is
  `undefined`; for each later phase it is the value returned by the previous phase's
  `run`. The value returned by the last phase's `run` is the workflow run's result, and
  `return await step.workflow({...})` returns that result from the script as well.

### `step.parallel(items, fn)`

- Calls `fn(item, index)` for every element of the array `items` concurrently and resolves
  to an array of results in the same order as `items`.
- At most {max_concurrency} agent threads run at the same time; extra `step.agent` calls
  wait in a queue until a slot is free.

### `step.agent({ agent, brief, schema? })`

- `agent`: exactly one of the predefined agent names: `"transcript-analyzer"` or
  `"memory-organizer"`. No other agent name, inline agent definition or subagent is
  accepted.
- `brief`: string — your own short task for this agent thread. Name the transcript path
  and/or the memory directory as the task needs; do not paste transcript text into it.
- `schema`: optional JSON Schema object. When given, a successful result is validated
  against it before it is returned to you.
- No other options are accepted: `step.agent` does not take a `timeout` option, and any
  extra option is refused (the call resolves to `{ ok: false, reason }` without running).
- Returns a Promise resolving to `{ ok: true, ...result }` on success, or to
  `{ ok: false, reason }` when the agent fails (error, rejection, cancellation, timeout
  or schema mismatch). A failed agent never throws by itself and never stops the run;
  wrap or inspect each result and check `result.ok`.
- With no schema, a successful `"transcript-analyzer"` result has
  `{ ok: true, summary: "<one paragraph>" }`.
- `"memory-organizer"` returns `{ ok: true, index_entries: <integer>, changes: [<string>, ...] }`
  when it succeeds. Pass this schema for it:

```json
{
  "type": "object",
  "properties": {
    "index_entries": {
      "type": "integer",
      "description": "number of [[slug]] entry lines in _index.md, counted from the file after the final edit"
    },
    "changes": {
      "type": "array",
      "items": { "type": "string" },
      "description": "one short string per rename, merge or fix, including any left undone"
    }
  },
  "required": ["index_entries", "changes"]
}
```

Run limits: one workflow run times out after {run_timeout_minutes} minutes; at that point
the run stops and waiting calls resolve to `{ ok: false, reason }`. The engine records
each thread's agent, brief, result, failure reason, duration and token usage.

### Example script shape

Adapt this to the message you were sent; do not copy the placeholder values. REPLACE
`inputs` with every transcript path listed in the message's `<inputs>` section, REPLACE
`memDir` with the memory directory path from the message, and REPLACE `groupSize` with
the number the message's grouping sentence asks for (for example `5` when it says
"groups of about 5"). Await each group with `step.parallel` before starting the next
group.

```js
const inputs = [ /* REPLACE: the transcript paths from the message, as quoted strings */ ];
const groupSize = 20; // REPLACE: the group size the message asks for
const memDir = "/absolute/path/to/memory"; // REPLACE: the memory directory from the message

return await step.workflow({
  name: "dream",
  description: "Analyze transcripts in groups, then organize the memory once",
  phases: [
    {
      title: "Analyze",
      detail: "One transcript-analyzer per transcript, in sequential groups",
      run: async (step) => {
        const all = [];
        for (let i = 0; i < inputs.length; i += groupSize) {
          const group = inputs.slice(i, i + groupSize);
          const results = await step.parallel(group, (path) =>
            step.agent({
              agent: "transcript-analyzer",
              brief:
                "Read the transcript at " + path + " in full and verify, enrich and " +
                "organize the memory directory at " + memDir + " with its facts. " +
                "Other analyzers are writing to the same directory at the same time.",
            })
          );
          all.push(...results);
        }
        return all;
      },
    },
    {
      title: "Organize",
      detail: "One memory-organizer after all analyzers",
      run: async (step) =>
        step.agent({
          agent: "memory-organizer",
          brief:
            "Tidy the memory directory at " + memDir + ": merge duplicates, fix " +
            "frontmatter and links, and complete _index.md.",
          schema: {
            type: "object",
            properties: {
              index_entries: {
                type: "integer",
                description: "number of [[slug]] entry lines in _index.md, counted from the file after the final edit",
              },
              changes: {
                type: "array",
                items: { type: "string" },
                description: "one short string per rename, merge or fix, including any left undone",
              },
            },
            required: ["index_entries", "changes"],
          },
        }),
    },
  ],
});
```
