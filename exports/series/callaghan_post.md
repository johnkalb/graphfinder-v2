# Meet a connector: Jon Callaghan (Facebook)

Image: `callaghan_worlds.png` (1080×1080, same style as `exports/connectors_post/frontier.png`).
Link in the first comment: `https://hooconnex.com/?ref=facebook-connector`

---

**Meet a connector: Jon Callaghan.**

You've probably never heard of him. In our map of 3,500 public figures, nobody's links reach more separate worlds for the number of links they have.

Callaghan is a venture capitalist at True Ventures. Public records tie him to 53 places: True Ventures' funds and the boards of companies it backed, including Fitbit, Peloton, Madison Reed and Ginger.io.

On their own, those 53 links don't look like much. Barack Obama has almost 18,000. But Callaghan's land in **13 separate worlds**: groups of people who are linked far more to each other than to anyone outside.

- **Silicon Valley venture world**, through True Ventures' funds and Fitbit's early board.
- **The national establishment** (Obama's world), through Peloton and Madison Reed.
- **Fitbit's own world**, **Ginger.io's world** (digital health), **Peloton's**, and **BrightRoll's** (ad tech).
- And smaller worlds most VCs never touch, through companies like Mystery Tackle Box (fishing gear) and his seat on the board of the Wild Salmon Center, a conservation group.

The image names each world after its best-known member. That doesn't mean he knows them. It shows how far apart these worlds are, and that one person sits in all of them.

That's what a connector looks like in the data: not the biggest network, but a network that reaches places no one else's does.

**Which worlds do *your* links reach?** On hooconnex, use Check My Contacts. Your address book is checked in your browser and never uploaded or stored. You choose which matches to add, and whether each one is visible to other members. Then "Show my worlds" lists the worlds you reach, and who connects you to each.

Link in the first comment.

---

## The data behind it (Nov 30 graph, same scores as the frontier post)

Graph: the 2026-11-30 build (`graph_scored.json.gz`, sha256 `084d6ca8…`). Full detail is in `series_data.json`.

**His scores, among 3,519 reference figures:**
- 53 links. Central: 45th percentile (z −0.29). Spanning: 100th percentile (z +2.33). He is on the frontier.
- The spanning score counts the 22 fine-grained communities among his links. The 13 "worlds" are the coarser top-level communities, the same 329 that "Show my worlds" on the site uses. On those, he is also at the 100th percentile.

**His 13 worlds.** "Label check" is *strong* when the best-known member has 50+ links and a low risk of being several namesakes merged; otherwise *weak*.

| World named for | Label check | Nodes in world | He reaches it through |
|---|---|---|---|
| Elon Musk | strong | 12,383 | True Ventures funds, Fitbit (2008–11 board), Kwedit, scanR, NeoSensory, SoFar Ocean, Spoondrift, Ditto.me, Keep Holdings, Palaran, SonicSensory, Big Clouds Investments, Fulsome Creek Investments |
| Barack Obama | strong | 569,624 | Peloton (2012–19 board), Madison Reed, AK Networks, AdKeeper, Ernesta Home, Madison Color, Vurve; also 2 donations (Biden Victory Fund, Harris Victory Fund) |
| Corey O'Connor | weak | 3,668 | Fitbit (2012–19 board) |
| Mark Limbaugh | weak | 6,008 | Ginger.io |
| Mathew Lapinski | strong | 73,450 | Peloton, Wild Salmon Center |
| Thomas Kurian | weak | 5,682 | BrightRoll |
| Richard Socher | weak | 10,374 | Mystery Tackle Box |
| Timothy R. Parry | weak | 29,978 | Milo.com |
| Justin Ishbia | strong | 6,967 | Pingpin |
| Sam Yagan | weak | 6,694 | GigaOm |
| Helen A. Crowley | strong | 7,452 | Cloverpop |
| Lior Susan | strong | 115,405 | Murj |
| Iqbaljit Kahlon | weak | 17,509 | Dahlia Labs |

How "best-known member" was chosen:
- the highest-PageRank verified person in the world;
- with 20+ links and a namesake risk below 0.5;
- skipping very common surnames. The namesake score is built on mostly American name frequencies, so names like Zhang, Xu, Patel or Rodriguez often stand for several people merged into one node. Without this rule the Fitbit world was labelled "Xiaoyan Zhang".

All of his links are to organizations (companies, funds, one nonprofit), not to people, so no private individuals are named.

## Merged-namesake check

**Not a merge.** All 53 links describe one person:
- True Ventures funds II through V and the Select funds;
- the boards of True Ventures portfolio companies;
- the Wild Salmon Center, consistent with Mystery Tackle Box;
- 2 donations.

Nothing points to a second Jon Callaghan.

**He is split, though, which means the post understates him.** Other nodes are almost certainly the same person:
- "Jonathan Callaghan": 16 links, including True Ventures VI–VIII and Select III–IV, Fitbit 2012–19, littleBits, Bloomspot and Collecta;
- "Jonathan Callaghan (True Ventures)": 1 link, to True Ventures;
- "CALLAGHAN, JONATHAN, DAVID": 1 link, to True Venture Management, L.L.C.;
- "Jon J. Callaghan" (PayNearMe, Handle Financial) is possibly him: unverified.

Merging them would add links and probably worlds. The post's claims are therefore conservative.

**Before posting:**
- Check the weak labels, especially Thomas Kurian (BrightRoll) and Richard Socher (Mystery Tackle Box). These may be namesakes or loose fits. If in doubt, rename those worlds by the company ("BrightRoll's world").
- The post doesn't mention the donations. They are public FEC records, but they aren't needed for the story.
