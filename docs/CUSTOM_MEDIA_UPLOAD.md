# Custom Media Upload

The trusted local preparation CLI imports an operator's PNG or JPEG and an English publication message. It works offline for review and uses private Supabase Storage when saving a draft. It never requests Facebook credentials or creates editorial approval. Edition 1 of `vision-sport-launch` remains the original launch artwork and wording. Use edition 2 for updated launch artwork, or a new content ID for a different story or campaign.

## Create and save campaign artwork

Write a short brief using verified story facts and the [brand guidelines](../brand/BRAND_GUIDELINES.md). Create artwork in your authorized design tool. Use legible 4:5 layouts and approved assets for corporate and recruitment campaigns. For an editorial comic, an authorized tool such as ChatGPT or Magnific can be used to create an original illustration with verified facts and room for captions. Review the picture, text, and rights before saving. No image-generation API is part of this pipeline.

From a PowerShell session in the Vision Sport checkout, create the ignored drafts folder, then save the local export as `drafts\artwork.png` or `drafts\artwork.jpg`. Keep drafts inside this checkout. Network locations, external URLs, traversal paths, device paths, and linked inputs are rejected.

```powershell
New-Item -ItemType Directory -Force .\drafts | Out-Null
notepad .\drafts\message.txt
```

Save the message as UTF-8. Add an English caption and verify claims, quotes, and scores before review. The preparation service validates the message encoding and presence. The operator is responsible for language and editorial accuracy.

## Generate the offline preview

Install the repository requirements into a Python 3.12 environment. The following example sets an explicit UTC schedule. Use the actual time intended for review and eventual publication.

```powershell
$draftArgs = @(
  '--content-id', 'reporter-recruitment',
  '--edition', '1',
  '--title', 'VISION SPORT | Join Our Global Reporter Network',
  '--category', 'global-recruitment',
  '--message-file', '.\drafts\message.txt',
  '--image-file', '.\drafts\artwork.png',
  '--scheduled-at', '2026-12-09T12:00:00Z'
)
python -m agents.publication_preparation @draftArgs --preview-only
Get-Content -Raw -Encoding UTF8 .\publication-preview\preview.json
Get-FileHash -Algorithm SHA256 .\publication-preview\banner.png
```

Open `message.txt` and the manifest's `image_filename` in `publication-preview`. A JPEG preview is named `banner.jpg`. The checksum identifies the **final** image bytes. The fingerprint binds those bytes and the exact message, schedule, destination, edition identity, and campaign category when selected. A successful preview replaces the previous standard files so the unused image extension is absent.

Manual input is decoded, limited to 10 MB and 20 million pixels, orientation-corrected, and re-encoded to remove source metadata. The retained format matches the input. By default the oriented image keeps its dimensions. Add `--normalize-4x5` to the same argument array for both preview and save to fit the entire art into a 1080 × 1350 navy canvas without stretching or cropping. Select `--template corporate` or `--template launch` instead of `--image-file` for built-in artwork, or select `--text-only` for a draft without an image. The original Pillow banner remains available through `--template-generated` and the existing launch workflow. A failed manual import never invokes the template.

## Save the exact edition

After an authorized operator applies and verifies the reviewed [Supabase migrations](SUPABASE_INTEGRATION.md), use a trusted backend PowerShell session. Inject the secret from your approved secret manager or an interactive masked prompt into this shell only. The child process inherits the backend environment. Keep these values out of the command history, files, browser, and preview.

```powershell
$env:SUPABASE_URL = Read-Host 'Hosted Supabase project URL'
$mediaSecret = Read-Host 'Supabase backend secret key' -AsSecureString
try {
  $env:SUPABASE_SECRET_KEY = [pscredential]::new('supabase', $mediaSecret).GetNetworkCredential().Password
  python -m agents.publication_preparation @draftArgs
  if ($LASTEXITCODE -ne 0) { throw 'Draft preparation failed.' }
} finally {
  Remove-Item Env:SUPABASE_URL, Env:SUPABASE_SECRET_KEY -ErrorAction SilentlyContinue
  $mediaSecret.Dispose()
  Remove-Variable comicSecret -ErrorAction SilentlyContinue
}
```

Use the same file bytes, schedule, and normalization flags as the offline preview. Compare the saved fingerprint and checksum with the reviewed preview. Repeating identical input is safe. Changes to the title, message, image, Page, schedule, or campaign category require a new edition. An unresolved attempt for another edition of the same content ID blocks live dispatch until evidence-backed reconciliation. Do not assign a new content ID to circumvent that control.

Follow the [trusted approval and controlled publication procedure](FIRST_LIVE_PUBLICATION.md). Share the exact local preview with the authorized reviewer through an approved private channel. After approval, use the existing **Controlled Facebook publication** workflow on `main` with `live` unchecked to verify the stored edition. Sending a real post still requires the separate live authorization in the runbook. Do not commit the unpublished files or attach them to a public workflow run. The existing preparation workflow continues to generate its built-in template and does not accept image URLs.

## Application service

VS-006 can pass authorized upload bytes to `ManualUpload`, call `build_draft()` for validation and preview bytes, then call `persist_draft()` with the server-side repositories. The `MediaSource` contract reserves `AI_GENERATED` for a future provider. Keep upload authorization and secrets in the backend. The only configured publication destination is the Vision Sport Page. Future destination selection must use an authenticated allowlist and prepare a fresh edition when it changes the fingerprint.

## Campaign categories

Run `python -m agents.publication_preparation --help` for the supported `--category` values, or see the [editorial and campaign categories](../brand/BRAND_GUIDELINES.md#editorial-and-campaign-categories). Category selection is available for any supported media source and is included in the manifest and immutable approval fingerprint.
