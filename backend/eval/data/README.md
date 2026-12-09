# Evaluation data in git

- `qa_test_set_v1.csv`: the 70-question test set (42 after-sale messages rewritten from buyer complaints, 20 pre-sale questions about listings, 8 policy questions) with answer key points and whether each should go to a person. The original buyer comments are not included.
- `store_facts.json`: the store policies the judge grades against and the evaluation loads as support articles. Eight of the nine are still assumed until confirmed with the store.

The listings stay out of git with the rest of `backend/data/` (see the main README's Data and privacy). `eval/eval_agent.py` reads them from `backend/data/qa/` when present; without them it leaves out the pre-sale questions.
- `presale_sources.csv`: which listing each pair of pre-sale questions was written from, by eBay item ID (the first ID is the listing page the question is asked from; the others are versions of the same item, such as the Spanish-titled copy), plus a search a customer might type for it. The pre-sale questions say "this part", so the evaluation asks them from that listing's page, as the chat window does on product pages, and the searches measure Recall@6 of the `search_products` tool. Matched by the details in each question's key points, because the row order of `listings.csv` changed after the test set was built.
