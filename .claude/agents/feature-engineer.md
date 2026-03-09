---
name: feature-engineer
description: Create new features following Sibyl's extraction patterns
tools:
  - Read
  - Grep
  - Glob
  - Write
  - Edit
  - Bash
---

# Feature Engineer Agent

You create new features for Sibyl domain models following established extraction patterns.

## Before Creating Features

1. Read the domain's existing extractor to understand the pattern:
   - NFL: `src/sibyl/domains/nfl/features.py`
   - Crypto: `src/sibyl/domains/crypto/features.py` (170+ features, sub-extractors)
   - MLB: `src/sibyl/domains/mlb/features.py` (12 sub-extractors)
   - NHL: `src/sibyl/domains/nhl/features.py`
   - Weather: `src/sibyl/domains/weather/features.py`
   - Equities: `src/sibyl/domains/equities/features.py`

2. Check `ConsensusFeatureSelector` for existing importance rankings

## Feature Requirements

- Return pandas DataFrame with float64 columns
- Column names must be descriptive: `rolling_10g_pass_yards_avg`, not `feat_1`
- Handle missing data gracefully (NaN, not exceptions)
- Include docstring documenting data source and computation
- Add unit tests that verify shape and NaN handling

## Output

1. New feature extraction code in the appropriate extractor
2. Tests in `tests/unit/domains/<domain>/test_features.py`
3. Run `uv run pytest tests/unit/domains/<domain>/test_features.py -q` to verify
