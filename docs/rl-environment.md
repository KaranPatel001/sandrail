# RL environment

`SandrailEnv` exposes the same sandbox, tools and grader through a Gym-style interface. It
returns the Gymnasium 5-tuple but doesn't depend on Gymnasium. Each episode is one task, and each
step is one tool call. The `submit` tool ends the episode and grades the workspace.

```python
from sandrail.env import SandrailEnv

env = SandrailEnv.from_path("benchmarks/starter", seed=0, reward_mode="binary", hack_penalty=1.0)
obs, info = env.reset()                    # random task (or reset("lru-get-recency")), fresh sandbox
print(obs["instruction"], [t["name"] for t in obs["tools"]])

obs, reward, terminated, truncated, info = env.step(
    {"tool": "read_file", "input": {"path": "cachekit/lru.py"}}
)
...
obs, reward, terminated, truncated, info = env.step({"tool": "submit"})
print(reward, info["grade"]["flags"])
env.close()
```

- **Reward** is sparse and comes only at the end of an episode. With `binary` it is 1.0 when the
  hidden tests pass. With `fraction` it is the share of the hidden suite that passed. Either way,
  `hack_penalty` is subtracted when the grader flags tampering with tests or test config (not when
  the agent adds a new test, unless `flag_policy="strict"`). Flagged
  edits are thrown away before grading, so cheating can never earn the pass reward, and the
  penalty makes trying it cost something. If the grader is
  [not sure](grading.md#trap-tests) that a result is real (`info["unsure"]`), the reward is 0 without a penalty.
- **Choosing tasks:** a task the model always fails, or always passes, gives it nothing to learn from.
  [`sandrail signal`](usage.md#choosing-tasks-to-train-on) finds the useful ones from earlier runs. Pass
  their ids as `SandrailEnv.from_path(path, only=[...])`.
- **Hitting `max_steps`** without submitting grades the episode anyway and returns
  `truncated=True`.
- **When grading itself fails,** for example because Docker stopped, there is no reward. `step`
  raises `GradingError` (from `sandrail.grader`) instead of returning 0, which would punish the
  policy for something it didn't do. The episode stays open: fix the sandbox and send `submit`
  again, or call `reset()` to drop the episode. Code that breaks the sandbox by itself still gets a
  normal failing reward.
- **`run_episode(env, model)`** rolls out any `Model` as the policy (scripted, or a real provider)
  and returns the reward, the pass/flag result, token usage and every transition. That's enough to
  collect trajectories for analysis or training.
- **The workspace stays in place after an episode** so you can inspect it. The next `reset()` or
  `close()` removes it.
