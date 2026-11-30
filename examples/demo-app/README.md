# Demo app

A deliberately small service for trying `localvm`: two routes (`/health`, `/hello`), three tests,
a Dockerfile and a Compose file. Inside the sandbox it builds and runs on the VM's own Docker
Engine. `examples/init-demo.sh` copies it into a fresh Git repository and runs `localvm init` there.
