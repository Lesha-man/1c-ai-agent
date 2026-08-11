# 1C integration fixture

This directory will contain the smallest deterministic 1C configuration needed to test the product's real platform integrations.

## Contract

The fixture must be repository-controlled source, reproducible on a clean Windows machine with supported 1C 8.3, and safe to destroy/recreate on every CI run.

Do not treat a manually maintained `.1CD` file as the source of truth.

## Initial object coverage

The first useful fixture should contain only enough metadata to exercise the important adapter paths, for example:

- one catalog with a simple managed form;
- one document with an object module and tabular section;
- one common module with deterministic BSL logic;
- one information register;
- deterministic code that can be changed and asserted by integration tests.

Object names and exact XML layout should be chosen by the implementation Issue after validating the selected upstream tooling and 1C 8.3.27 import/export format.

## Required lifecycle

1. create a new temporary file infobase;
2. import/load this fixture;
3. run a known baseline assertion;
4. perform the adapter operation under test;
5. verify the changed state;
6. destroy the run-specific infobase.

No integration test may depend on state left by a previous test run.
