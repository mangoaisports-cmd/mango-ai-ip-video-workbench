# Local Data

The workbench is designed so mutable information lives outside the repository.

## Data Roots

- `MANGO_DATA_ROOT`: jobs, uploaded material, local outputs, render caches, and
  status records.
- `MANGO_CONFIG_ROOT`: local profile configuration and non-public preferences.

Set both values before starting a shared or long-running installation. The
repository keeps only `data/.gitkeep`; all other data paths are ignored by Git
and rejected by the public exporter.

## Sensitive Material

Do not place any of the following under source control:

- Provider keys, tokens, cookies, browser profiles, or account aliases.
- A person's likeness, voice sample, consent artifact, or identity asset.
- Source media, benchmark downloads, generated media, covers, or captions.
- Platform metrics, receipts, customer data, fact ledgers, or local job state.

Use the allow-list export command before sharing a source snapshot.
