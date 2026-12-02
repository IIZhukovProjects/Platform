"""Durable probe creation acknowledgment; never a health/admission proof."""


def accepted_probe(probe, delivery_id, operations):
    return {'protocol': 'probe-accepted-v1', 'status': 'accepted',
            'probeId': probe['id'], 'deliveryId': delivery_id,
            'issuedAt': probe['issued_at'], 'expiresAt': probe['expires_at'],
            'operations': operations}
