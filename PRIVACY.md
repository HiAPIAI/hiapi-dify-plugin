# Privacy Policy — HiAPI plugin for Dify

Last updated: 2026-12-14

## Who runs this plugin

This plugin is published by HiAPI (https://hiapi.ai). It is a thin client: it
forwards the generation request you build in Dify to the HiAPI API
(`https://api.hiapi.sh`) and returns the generated file to Dify.

## What data the plugin handles

| Data | Why | Where it goes |
| --- | --- | --- |
| HiAPI API key | Authenticate requests | Stored by Dify as provider credentials; sent only to `api.hiapi.sh` over HTTPS |
| Prompts / texts you submit | The generation request itself | Sent to `api.hiapi.sh` |
| Image URLs you pass for image-to-image / image-to-video | The generation request itself | Sent to `api.hiapi.sh` |
| Generated media and public result URLs | Returned to your Dify app | Downloaded from HiAPI storage into your Dify instance |
| Task ids and model ids | Show progress / collect results later | Sent to `api.hiapi.sh`, returned to Dify |

The plugin does **not** send telemetry, analytics or usage data anywhere else.
It does not store your API key on disk: the key lives in Dify's credential
storage and in the running plugin process memory.

## Model catalog

To pick the right parameter names the plugin reads the public model catalog at
`https://hiapi.ai/docs/models.json` (no credentials). If that request fails, a
bundled snapshot of the same file is used.

## Third parties

Generation is performed by HiAPI and by the upstream model providers behind each
model. Requests are processed under the HiAPI terms of service
(https://hiapi.ai/terms) and privacy policy (https://hiapi.ai/privacy). Your API
key is never shared with those upstream providers.

## Data retention

Generated files are kept on HiAPI storage according to the task storage mode
(temporary results expire; the URL text returned by the tools shows the expiry
when the API provides it). Files copied into Dify follow your Dify retention
settings. Task records on the HiAPI side follow the HiAPI policy.

## Contact

Questions about this plugin: support@hiapi.ai
