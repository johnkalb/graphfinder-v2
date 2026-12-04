# Six degrees: steps between verified public figures

For a later "six degrees" post. Graph: the 2026-11-30 build (`graph_scored.json.gz`, sha256 `084d6ca8…`), the same one the frontier and connector posts use. Histograms are in `series_data.json` → `six_degrees`.

## Method
- **Figures:** 31,164 verified public figures: people on the /demo verified list with 10+ links and a namesake risk below 0.5. The risk cut drops likely merged namesakes, which would make paths look artificially short.
- **Sample:** 1,000 figures chosen at random (seed 2026), each measured to all 31,163 others. That gives 31.2 million pairs.
- **Steps:** unweighted shortest paths on the whole graph, the same "steps" users see on the site.
  - A step can pass through an organization: person → board → person counts as 2 steps.
  - So "5 steps" is roughly 2–3 people in between, not 5.
- **Two versions:**
  - all links;
  - without links that are *only* political donations (1.37M of 9.95M links). Donations to big campaign committees act as giant shortcuts.

## Results

| | All links | Without donation-only links |
|---|---|---|
| Pairs connected at all | 99.95% | 99.91% |
| **Average steps** | **4.65** | **5.08** |
| **Median steps** | **5** | **5** |
| Within 6 steps | 98.0% | 94.9% |
| Longest path found | 11 | 12 |

Share of pairs by number of steps:

| Steps | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9+ |
|---|---|---|---|---|---|---|---|---|---|
| All links | 0.01% | 2.1% | 8.6% | 38.0% | 26.8% | 22.4% | 1.7% | 0.4% | 0.01% |
| No donation-only links | 0.00% | 0.5% | 3.3% | 27.9% | 30.0% | 33.1% | 4.2% | 1.0% | 0.04% |

## Notes for the post
- The headline holds: two public figures are a median of **5 steps** apart, and 95–98% are within 6.
- The fair figure to quote is **5.1 steps without donations**. With donations it drops to 4.65, but much of that drop comes from donors sharing large campaign funds, not from knowing each other.
- These are public figures in a public-records graph, which is denser among the well-known than among everyone. The figure says nothing about the general population.
- The sample is 1,000 sources, not every pair. The pairs from one source are correlated, so the precision isn't measured exactly, but a different sample should move the averages by only a few hundredths of a step.
