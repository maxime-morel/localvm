"""localvm's test suite: it needs neither sbx, KVM, Docker nor the network."""
import os

# localvm refuses to run while these variables select a Docker engine or an sbx installation
# (vm.selectors). A developer's shell may set them, rootless Docker's DOCKER_HOST for one, so the
# tests run without them; the tests of that refusal set their own values.
for _selector in [k for k in os.environ if k.startswith(('DOCKER_', 'COMPOSE_', 'SANDBOXES_'))]:
    os.environ.pop(_selector)
