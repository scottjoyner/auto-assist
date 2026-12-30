CREATE CONSTRAINT magnitude_observation_id_unique IF NOT EXISTS
FOR (o:MagnitudeExecutionObservation) REQUIRE o.observation_id IS UNIQUE;
CREATE CONSTRAINT magnitude_provider_receipt_unique IF NOT EXISTS
FOR (o:MagnitudeExecutionObservation) REQUIRE o.provider_receipt_key IS UNIQUE;
