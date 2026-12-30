// Explicit operator review required before applying to a production graph.
// Separate evidence label: never grants task or inference admission.
CREATE CONSTRAINT local_review_observation_id_unique IF NOT EXISTS
FOR (o:LocalReviewObservation) REQUIRE o.observation_id IS UNIQUE;
CREATE CONSTRAINT local_review_provider_receipt_unique IF NOT EXISTS
FOR (o:LocalReviewObservation) REQUIRE o.provider_receipt_key IS UNIQUE;
