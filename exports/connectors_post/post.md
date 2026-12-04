# Connectors post (Facebook): central vs spanning Pareto frontier

Image: `frontier.png` (3,500 verified public figures; orange line = the Pareto frontier).
Put the link in the first comment, not the post: `https://hooconnex.com/?ref=facebook-sc`

---

**Who's the best-connected person in America: Barack Obama, or a venture capitalist you've never heard of?**

It depends what you mean by connected.

Network researchers distinguish two kinds of social capital:

**Central:** lots of connections, to people who are themselves well connected.
**Spanning:** connections that reach into separate worlds that don't otherwise meet.

The second kind is the one that pays. Sociologist Ronald Burt found that people whose contacts bridge separate groups get promoted faster and have better ideas, because they hear things first and can connect people who would never meet otherwise.

We scored 3,500 public figures on both, using public records: board seats, business filings, schools, political donations. Nobody beats the people on the orange line on both at once.

At one end are Obama, Clinton and Romney: enormous networks, though partly because every campaign donation is a public record. At the other end are VCs like Jon Callaghan, Seth Levine and Samir Kaul. For the number of connections they have, their links reach more separate worlds than almost anyone's.

The best-connected people often aren't the most famous ones. They're the ones you meet and then hear "Oh, you should know Sarah."

**Which worlds do *your* links reach?** On hooconnex, use Check My Contacts. Your address book is checked in your browser and never uploaded or stored. You choose which matches to add, and whether each one is visible to other members. Then "Show my worlds" lists the parts of the network you're connected to, and who connects you to each one.

Link in the first comment.

---

**First comment:** https://hooconnex.com/?ref=facebook-sc

## Notes on the analysis (2026-11-30)

- **Central** = mean of the z-scores of log degree and log weighted PageRank (damping 0.85, link probability as the weight).
- **Spanning** = log(number of Louvain communities among a person's neighbours), with the effect of log degree removed by regression; the leftover is z-scored.
  - It measures worlds *for the number of links*. Obama's links reach 260 level-1 worlds in total; Callaghan's reach 13.
  - Because the degree effect is removed, spanning is uncorrelated with link count by construction. That is why the post doesn't claim "people are strong on one or the other."
- **Reference set:** 3,520 verified figures with 50+ links. Excluded: likely merged namesakes (expected same-name people ≥ 0.5) and Amit Shah, a known merge.
- **Stability:** across 4 community-detection seeds, the rank correlation is 0.94–0.96. Callaghan, Levine and Kaul are at the 98th–100th spanning percentile in every run.
- **Caveats:**
  - Politicians' centrality is mostly donations (17,717 of Obama's 17,987 links).
  - Chirag Shah, Mehul Patel and Ajay Agarwal may be merged namesakes: don't cite them until checked.
  - Logged-out visitors land on /welcome, so the call to action leads to sign-up requests.
