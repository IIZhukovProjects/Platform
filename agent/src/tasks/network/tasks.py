"""Dispatch fixed network actions through the installed network component."""


def perform(runtime, root, action, payload):
    if action == "internet-wg-sessions":
        from ...modules.internet import read_sessions, session_instance

        if root.name != session_instance(payload):
            raise ValueError("Session instance differs from assigned node/generation")
        return read_sessions(runtime, root, payload)
    if action == "internet-wg-forward":
        from ...modules.internet import apply_forward, forward_instance

        if root.name != forward_instance(payload):
            raise ValueError("WG forwarding instance differs from node/generation")
        return apply_forward(runtime, root, payload)
    if action == "internet-relay":
        from ...modules.internet import apply_relay, relay_instance

        if root.name != relay_instance(payload):
            raise ValueError("Relay instance is not bound to node/component/generation")
        return apply_relay(runtime, root, payload)
    if action == "internet-transport":
        from ...modules.internet import apply_transport, transport_instance

        if root.name != transport_instance(payload):
            raise ValueError("Transport instance is not bound to node/link/generation")
        return apply_transport(runtime, root, payload)
    if action == "internet-control":
        from ...modules.internet import apply_control, control_instance

        if root.name != control_instance(payload):
            raise ValueError("Control instance is not bound to route/node")
        return apply_control(runtime, root, payload)
    if action == "internet-wg":
        from ...modules.internet import InternetNode

        if root.name != "internet-node-" + payload.get("nodeId", ""):
            raise ValueError("Internet task instance is not bound to its VPS")
        return InternetNode(runtime, root).apply(payload)
    raise ValueError("Unknown network operation")
