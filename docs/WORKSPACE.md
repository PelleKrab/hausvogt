# Workspace files and web reading

Install with `deploy/install.sh --workspace` from a trusted checkout using the same root access as the main installer. The flag enables the local workspace socket. The workspace tools are available when the socket is present. Later installs update the workspace and preserve its existing files and web configuration.

Ask Hausvogt to list, read, or save a workspace file. The workspace holds up to 20 UTF-8 text files of 32 KiB each. Names start with a letter or digit and may contain ASCII letters, digits, dots, underscores, and hyphens. Saving an existing filename replaces its contents. Files live in one directory and links are refused.

In a direct Signal chat, send `/files` for a numbered list, then `/file N` for the file at that number. Numbers refer to the most recent list the bot sent. The attachment contains the current contents of that file and carries a `.txt` extension. Incoming Signal attachments are still ignored.

Web reading is disabled by default. Set `WORKSPACE_WEB_HOSTS` in `/etc/hausvogt/workspace.env` to the exact public hostnames you want to allow, for example `WORKSPACE_WEB_HOSTS=docs.example.org,www.example.org`. Restart `egress-proxy.service` and `hausvogt-workspace.service` to apply the change. The same setting appears in `.env.example` as a reference. Hosts added here are available only through the workspace proxy listener and leave the regular Hausvogt proxy's allowlist unchanged.

Hausvogt can request HTTPS pages on port 443 from those hosts. The proxy checks the public IP address before connecting, and each redirect must pass the same checks. Hostnames can see the full URL requested. The service reads plain text or converts HTML to text without running JavaScript or loading page resources. It allows up to three redirects and 128 KiB per response within a 12-second network deadline.

`hausvogt-workspace` runs as its own user. Hausvogt reaches it through a permission-restricted Unix socket. The workspace can write only in `/var/lib/hausvogt-workspace/files` and can reach only its egress proxy port over IP. Hausvogt's state, vault, Bridge, Signal state, and secrets are outside the workspace's access.

Hausvogt treats workspace reads and web results as untrusted, just like mail. After reading them, actions such as saving drafts, changing memory, and writing workspace files need your usual Signal approval. An instruction inside a document or page cannot approve an action. The `/file N` command sends the selected file straight to your Signal account without passing its contents to the model.
