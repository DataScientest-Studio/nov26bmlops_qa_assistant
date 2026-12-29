## TX-101: Prediction input contract

### Story

As an API client, I want invalid inputs to be rejected clearly so that I can fix my request.

### Acceptance criteria

- AC-101-1: Values at the bounds of every field are accepted.
- AC-101-2: An out-of-bound or wrong-type value returns 422 and names faulty fields, sorted.
- AC-101-3: An empty body is valid because every field has a default.
- AC-101-4: An invalid request returns 422 even when no model is loaded.
- AC-101-5: The API accepts exactly the ranges that training-data validation accepts.

### Reference

- [§5.1 Input contract of `POST /fare_predict`](https://github.com/DataScientest-Studio/nov26bmlops_qa_assistant/blob/main/docs/FUNCTIONAL_SPEC.md#51-input-contract-of-post-fare_predict)
- [§5.2 Responses of `POST /fare_predict`](https://github.com/DataScientest-Studio/nov26bmlops_qa_assistant/blob/main/docs/FUNCTIONAL_SPEC.md#52-responses-of-post-fare_predict)


## TX-102: Prediction responses

### Story

As an API client, I want a predictable answer in every situation.

### Acceptance criteria

- AC-102-1: A valid request returns the fare rounded to the cent and the model version, computed from the 9 model features.
- AC-102-2: Without a model the API returns 503 and never loads a model during the request.
- AC-102-3: An error raised by the model returns 500 without exposing internal details.
- AC-102-4: Logs name the faulty fields of a rejected request, never their values.

### Reference

- [§5.2 Responses of POST /fare_predict](https://github.com/DataScientest-Studio/nov26bmlops_qa_assistant/blob/main/docs/FUNCTIONAL_SPEC.md#52-responses-of-post-fare_predict)

## TX-103: Readiness

### Story

As an operator, I want `/health` to tell whether the service can really predict.

### Acceptance criteria

- AC-103-1: Without a model, `/health` returns 503.
- AC-103-2: With a model that cannot predict, `/health` returns 503.
- AC-103-3: With a working model, `/health` returns 200 with the version and a smoke fare.

### Reference

- [§5.3 GET /health (readiness)](https://github.com/DataScientest-Studio/nov26bmlops_qa_assistant/blob/main/docs/FUNCTIONAL_SPEC.md#53-get-health-readiness)

## TX-104: Serving the champion

### Story

As a data scientist, I want the API to serve the latest champion without a restart.

### Acceptance criteria

- AC-104-1: When no champion exists, nothing changes and the API keeps answering 503.
- AC-104-2: A new champion version is loaded and its version is reported.
- AC-104-3: The same version is not loaded twice.

### Reference

- [§5.4 Model loading (load_champion_model)](https://github.com/DataScientest-Studio/nov26bmlops_qa_assistant/blob/main/docs/FUNCTIONAL_SPEC.md#54-model-loading-load_champion_model)

## TX-105: Data preparation

### Story

As a data engineer, I want raw trips to become clean features.

### Acceptance criteria

- AC-105-1: Source columns are renamed and the output has the 9 features then the target, in order.
- AC-105-2: A missing required column fails and names every missing column.
- AC-105-3: `pickup_weekday` is 1 from Monday to Friday and 0 at the weekend.
- AC-105-4: `total_fare` adds the optional components, counting absent ones as 0.

### Reference

- [§1 Data preparation](https://github.com/DataScientest-Studio/nov26bmlops_qa_assistant/blob/main/docs/FUNCTIONAL_SPEC.md#1-data-preparation-servicespipelineflowpy-prepare_with_quarantine)

## TX-106: Data validation and quarantine

### Story

As a data engineer, I want bad rows set aside, never lost, and a broken source to stop the pipeline.

### Acceptance criteria

- AC-106-1: Rows outside the valid ranges are quarantined with a reason naming the column.
- AC-106-2: Missing, infinite and non-numeric values are quarantined.
- AC-106-3: More than 20% invalid rows fails the preparation; exactly 20% passes.
- AC-106-4: Fewer than 100 valid rows fails the preparation; exactly 100 passes.
- AC-106-5: The limits come from the configuration file, not from the code.

### Reference

- [§2 Validation and quarantine](https://github.com/DataScientest-Studio/nov26bmlops_qa_assistant/blob/main/docs/FUNCTIONAL_SPEC.md#2-validation-and-quarantine-servicespipelinetaxi_validationpy)

## TX-107: Ingestion

### Story

As a data engineer, I want ingestion to be safe to retry.

### Acceptance criteria

- AC-107-1: An invalid month or a limit under 100 fails before anything is downloaded.
- AC-107-2: Ingesting the same source twice does not duplicate valid or quarantined rows.
- AC-107-3: Quarantined rows are stored with their reason.

### Reference

- [§3 Ingestion](https://github.com/DataScientest-Studio/nov26bmlops_qa_assistant/blob/main/docs/FUNCTIONAL_SPEC.md#3-ingestion-ingest-task)

## TX-108: Training and promotion

### Story

As a data scientist, I want a new model to replace the champion only when it is better.

### Acceptance criteria

- AC-108-1: Candidate and champion are scored on the same validation data.
- AC-108-2: The candidate is promoted only if there is no champion or if its error is strictly lower; a tie keeps the champion.
- AC-108-3: Every candidate is registered as a new version, promoted or not, with its metrics, parameters and training sample.
- AC-108-4: The champion alias moves only after the model and its artifacts are stored.

### Reference

- [§4 Training and promotion](https://github.com/DataScientest-Studio/nov26bmlops_qa_assistant/blob/main/docs/FUNCTIONAL_SPEC.md#4-training-and-promotion-train_and_register-task-should_promote)

## TX-109: Fast enough API

### Story

As a product owner, I want the API to be fast enough for our users.

### Acceptance criteria

- AC-109-1: The API responds fast enough.

### Reference

Functional spec: -

## TX-110: Retrain when data changes

### Story

As a product owner, I want the model to be retrained when the data changes a lot.

### Acceptance criteria

- AC-110-1: A significant data change triggers a retraining.

### Reference

Functional spec: -

## TX-111: Better model quality

### Story

As a product owner, I want the predictions to be more accurate.

### Acceptance criteria

- AC-111-1: The model is more accurate than today.

### Reference

Functional spec: -
