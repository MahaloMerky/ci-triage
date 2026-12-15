# ci-triage: calibrated triage for CI failures

**When a CI build fails, is it a real bug or just noise?** This project sorts failed GitHub Actions runs into *flaky test*, *infrastructure*, *dependency* or *real bug*. Flaky and infrastructure failures are rerun automatically, and real bugs go to the author with a diagnosis. The main work is measuring whether the classifier's confidence can be trusted, and what each decision rule costs.

> **Status:** 🚧 In progress. Every number in this README is a placeholder (`TBD`) until the evaluation runs are finished.

---

## Headline results

| Approach | Macro F1 | ECE ↓ | Cost / 1k failures | p50 latency | Real bugs auto-rerun ↓ |
|---|---|---|---|---|---|
| Regex heuristics (baseline) | TBD | n/a | ~$0 | TBD | TBD |
| TF-IDF + logistic regression (isotonic-calibrated) | TBD | TBD | ~$0 | TBD | TBD |
| LLM with self-reported confidence | TBD | TBD | TBD | TBD | TBD |
| Jev (raw probabilities) | TBD | TBD | TBD | TBD | TBD |
| Jev (recalibrated) | TBD | TBD | TBD | TBD | TBD |
| **Cascade: Jev → LLM only when uncertain** | TBD | TBD | TBD | TBD | TBD |

**Bottom line (to be written):** *"At a confidence threshold of X, auto-rerunning saved Y CI-hours per 1,000 failures while sending Z% of real bugs back through CI."*

---

## Why this matters

CI failures cost teams in two ways:

- **Flaky failures waste attention.** Developers stop trusting red builds, rerun by reflex, and eventually miss real failures.
- **Every triage decision has a price.** Rerunning a real bug delays the fix. Escalating a flaky failure wastes an engineer's time. Sending every log to a frontier LLM is expensive at scale.

So the useful question isn't only "can a model classify a log?" It's **"what confidence threshold minimizes total cost, and is the model's confidence reliable enough to set that threshold?"**

---

## How it works

```
failed run ──► log extractor ──► Jev (typed questions from ontology)
                                   │
                ┌──────────────────┼───────────────────────┐
                ▼                  ▼                       ▼
       confident: flaky/infra   uncertain           confident: real bug/dependency
                │                  │                       │
          auto-rerun          LLM deep pass ───────►  route to author
                                   │                  + LLM diagnosis
                                   ▼
                          decision + explanation
```

1. **Log extractor.** Pulls the failing job's log, keeps the failing step, error lines and a window of context around them, and strips timestamps and ANSI codes. The result fits in Jev's 32K-token context window.
2. **Fast pass (Jev).** Asks the typed questions defined in [`ontology/failures.yaml`](ontology/failures.yaml) and returns a class plus a probability.
3. **Routing.** Routing is based on calibrated confidence and an explicit cost model (see [Decision analysis](#decision-analysis)).
4. **Slow pass (LLM).** Only uncertain cases go to an LLM. It returns a class plus a written diagnosis.

---

## Failure ontology

The categories are written down explicitly before any model runs. Ambiguous cases show up as near-50/50 probabilities, which point to definitions that need tightening.

| Class | Definition | Typical evidence | Action |
|---|---|---|---|
| `flaky_test` | Test result is not deterministic for the same code and environment | Timeouts in async tests, order-dependent failures, passes on rerun | Auto-rerun |
| `infrastructure` | Failure outside the code under test | Runner out of disk, network errors, registry 5xx, cancelled runners | Auto-rerun with backoff |
| `dependency` | An upstream package or tool changed | Version resolution errors, removed APIs in a new release | Pin or notify |
| `real_bug` | The change under test broke behavior | Assertion failures tied to changed files, compile errors | Route to author |

```yaml
# ontology/failures.yaml (excerpt)
questions:
  failure_class:
    type: choice
    options: [flaky_test, infrastructure, dependency, real_bug]
  touches_changed_files:
    type: yes_no
    prompt: "Does the failing stack trace reference files changed in this commit?"
  network_related:
    type: yes_no
    prompt: "Is the root error a network, DNS, or registry failure?"
```

---

## Data and ground truth

**Source:** Public GitHub Actions history from large open-source repositories, collected with the GitHub REST API (workflow runs, jobs, run attempts and logs). The repository list is in [`data/repos.txt`](data/repos.txt).

**Labeling without hand annotation.** GitHub records every rerun of a run as a new `run_attempt`, which yields labels for free:

| Observed pattern | Label |
|---|---|
| Attempt 1 fails, later attempt passes on the **same commit** | `flaky_test` or `infrastructure` (split by log evidence) |
| Fails on every attempt, fixed by a later commit that touches the failing code | `real_bug` |
| Fails on every attempt, fixed by a lockfile or dependency-only commit | `dependency` |

**Hand-checked gold set:** About 300 failures labeled by hand, stratified by class and repo, used to measure how noisy the automatic labels are. All headline metrics are reported on this set.

**Known label noise:**
- A real race condition can pass on rerun and get labeled flaky.
- Persistent infrastructure outages can look like real bugs.
- Logs expire after the repository's retention period, so older runs may be missing.

---

## Evaluation

**Classification:** macro F1, per-class precision and recall, and a confusion matrix.

**Calibration:**
- Reliability diagrams and expected calibration error (ECE) for each approach.
- Recalibration with isotonic regression on a held-out split.
- A **cross-repo test**: calibrate on repos A–C, then evaluate on repo D to measure how far confidence drifts on a new codebase.

**Efficiency:** cost per 1,000 failures, p50 and p95 latency, and the share of failures sent to the LLM pass.

**Robustness:** results split by log length, language ecosystem (Python, JS, Go, Rust) and repo.

All stochastic runs repeat 5 times. Metrics are reported with bootstrap 95% confidence intervals.

---

## Decision analysis

Each routing decision is scored with an explicit cost model:

```
total_cost = C_rerun_bug   × (# real bugs auto-rerun)
           + C_escalate    × (# flaky/infra failures escalated to a human)
           + C_ci_minute   × (CI minutes spent on reruns)
           + C_llm         × (# LLM calls)
```

Default costs are in [`config/costs.yaml`](config/costs.yaml) and can be changed for any team's numbers. The notebook [`notebooks/04_thresholds.ipynb`](notebooks/04_thresholds.ipynb) sweeps the confidence threshold and plots total cost, showing the best threshold and how sensitive it is to each cost assumption.

---

## Data collection

GitHub deletes run logs after 90 days, so collection runs every day in this repo's own Actions ([`.github/workflows/collect.yml`](.github/workflows/collect.yml)):

- `ci_triage.collect` saves every completed run for the repos in [`data/repos.txt`](data/repos.txt). Runs that failed or were rerun get full detail: every attempt, the jobs, failed-job logs and the commit's changed files.
- Each day's new files are uploaded as `raw-<date>.tar.gz` to a monthly release (`data-YYYY-MM`). Release assets don't expire.
- [`data/collection_log.txt`](data/collection_log.txt) records what each run collected.

To rebuild the full dataset locally:

```bash
mkdir -p archive data/raw
for tag in $(gh release list --limit 1000 --json tagName --jq '.[].tagName' | grep '^data-' | sort); do
  gh release download "$tag" --pattern 'raw-*.tar.gz' --dir archive --skip-existing
done
for f in $(ls archive/raw-*.tar.gz | sort); do tar -xzf "$f" -C data/raw; done
```

**Flakiness by replay.** `ci_triage.fork_rerun` reruns an upstream project's workflow N times per commit on a fork. It produces per-job pass/fail rates that don't depend on which failures developers chose to rerun. Run it by hand: it prints its plan and starts nothing without `--yes`.

---

## Repository layout

```
ci-triage/
├── config/            # cost model, model settings
├── data/              # repo list, collected runs (gitignored), gold set
├── ontology/          # failure taxonomy and typed questions
├── src/ci_triage/
│   ├── collect.py     # GitHub API collection
│   ├── label.py       # rerun-based automatic labeling
│   ├── extract.py     # log cleaning and windowing
│   ├── classifiers/   # regex, sklearn, llm, jev, cascade
│   ├── evaluate.py    # metrics, calibration, bootstrap CIs
│   └── route.py       # decision logic and cost model
├── notebooks/         # EDA, label audit, calibration, thresholds
├── action/            # optional GitHub Action for live triage
└── tests/
```

---

## Quickstart

```bash
git clone https://github.com/MahaloMerky/ci-triage && cd ci-triage
uv sync                      # or: pip install -e .

export GITHUB_TOKEN=...      # read-only public scope is enough
export TYPESAFE_API_KEY=...  # for Jev
export LLM_API_KEY=...       # for the slow pass

python -m ci_triage.collect --repos data/repos.txt --since 2026-09-01
python -m ci_triage.label
python -m ci_triage.evaluate --models regex,sklearn,llm,jev,cascade
```

Results are written to `results/` as CSV files plus the figures used in this README.

---

## Limitations

- Automatic labels are noisy (see above). Conclusions rest on the hand-checked gold set, which is small.
- Public open-source CI may not match private enterprise CI (different flakiness profiles and infrastructure).
- Jev's probabilities are only as good as their calibration *on this data*. The cross-repo test exists to check this, not to assume it.
- Vendor model pricing and behavior change over time. Every result records the model version and run date.

---

## Roadmap

- [ ] Collection and automatic labeling for 5 repos
- [ ] Gold-set annotation and label-noise audit
- [ ] Baselines (regex, sklearn)
- [ ] Jev and LLM classifiers, plus the cascade
- [ ] Calibration and cross-repo study
- [ ] Threshold and cost analysis
- [ ] GitHub Action for live triage on a demo repo
- [ ] Blog post write-up

---

## License

MIT
