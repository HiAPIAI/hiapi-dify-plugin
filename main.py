from dify_plugin import DifyPluginEnv, Plugin

# Media tasks can take 10-30 minutes (video), and the tools only answer once the
# file is ready, so the SDK's idle request limit must be far longer than the
# default. The per-call waiting budget is enforced by the tools themselves.
plugin = Plugin(DifyPluginEnv(MAX_REQUEST_TIMEOUT=86400))

if __name__ == "__main__":
    plugin.run()
