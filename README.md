# SANOVIO

A local Streamlit workspace for preliminary hospital procurement review. Buyers can compare supplier products, inspect catalog evidence, request clarification and reassess selected products. Suppliers can review questions and submit answers. Questions stay local. The app has no authentication and does not provide clinical approval.

## Install

Use [uv](https://docs.astral.sh/uv/) from this directory. Python 3.14 and the direct dependency versions are specified in the project files. Dependency installation requires access to a package index or a populated cache. This snapshot has no lockfile. Resolve it once and retain the generated lockfile for subsequent installations.

```sh
uv lock
uv sync --locked
```

## Offline Demo

```sh
uv run python run_offline.py
```

Open the local address printed by Streamlit. After installation, the demo needs no API key, online catalog or model connection. It replays recorded search rankings and initial requirement checks for a 10 ml Luer-Lock syringe, a 0.8 × 40 mm cannula and nitrile gloves. The two files under `data/demo/` contain selected observations, identities, rankings, initial categories, evidence and proposed questions from three completed runs. The app treats them as read-only.

1. In **Hospital Buyer**, choose **Einmalspritze 10 ml Luer-Lock steril** and click **Find alternatives**.
2. Open **Supplier Product Manager**, choose BD and find article 300912. Try an unclear answer, then submit **Yes** or **No**. For questions offering connector alternatives, type **Luer-Lock**, **Luer-Slip** or **Luer-Ansatz**.
3. Return to the saved hospital request and reassess updated products. Compare the recorded baseline with the latest decision and history.

Validation and reassessment are deterministic simulations limited to the recorded questions. A negative response can contradict a requirement. A positive response resolves only the corresponding check. The demo does not perform new searches or interpret free-form medical evidence. Accepted evidence can carry over to later requests for the same product.

## Online

Confirm permission to transmit the supplied data to Nebius before launching. Copy `.env.example` to `.env` and set `NEBIUS_API_KEY`, or supply it in your environment. Optional settings control the supplier validation model and timeout. Online preparation and model calls can incur charges.

```sh
uv run python run_online.py
```

On first launch the terminal shows preparation progress. Qwen discovers article numbers in both PDFs and extracts page observations. Python combines observations by supplier article. The normalizers use DeepSeek for eligible products and hospital descriptions. Online IDs derive from supplier, source filename and article number. The app builds the field-aware BM25 index in memory. Newly entered descriptions are normalized on demand.

The launcher stages outputs under `generated/` and writes a checksum manifest after generation and index checks. Missing, changed or damaged artifacts or changed inputs trigger preparation again. A failed stage stops startup. Check the terminal, API access and quota before retrying. Model extraction can vary and may miss information even when structural checks succeed. To force a fresh build, stop the app and run:

```sh
uv run python run_online.py --regenerate
```

Regeneration retains application history. Review old evidence before reuse if a supplier changes the meaning of an article number. Demo IDs come from the original recordings and are independent of online IDs.

## Architecture and local files

Both launchers lock the mode for the same `app.py`. The online LangChain agent requests retrieval and assessment. The assessor shares requirements across parallel batches, retries temporary errors and records partial results. Buyers can retry failed products separately. Qwen validates supplier replies. Accepted replies enrich product copies at assessment time. Rejected attempts are audited separately. Supplier submission never triggers automatic reassessment.

The first use initializes `generated/app_state.json` or `generated/demo_state.json` independently. Each contains local request history and supplier records. The same ignored directory holds the two article registries, raw products, normalized products and hospital descriptions, manifest, locks and `traces/`. Treat these files as sensitive. To start a fresh demo, stop the app and archive only `generated/demo_state.json` outside the repository.

## Distribution review

The assignment inputs are `suppliers_data/product_catalog_01.pdf` (B.Braun), `suppliers_data/product_catalog_02.pdf` (BD) and `hospital_data/sample-challenge-v01.xlsx`. Obtain the assignment provider's permission before publishing these files or derived material, including both demo JSON files. Keep credentials, generated data, supplier answers and traces private.
