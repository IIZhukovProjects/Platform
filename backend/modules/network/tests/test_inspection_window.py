"""Overlap two inspections of one unchanged grant without reviving stale work."""
import pytest
from sqlalchemy import update
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps import repository
from .test_transport_credentials import system
from .test_probe_acceptance import probe_backend, configured, job_count


def first_job(system, receipt):
    return system.store.get_job(receipt['operations'][0]['operationId'])


@pytest.mark.parametrize('plane',['transport','relay'])
def test_previous_inspection_can_finish_while_its_successor_is_pending(system,plane):
    service,_,_,_,submit,_=configured(system,plane)
    first=submit('previous',True);second=submit('successor',True)
    request=service.authorize_job(first_job(system,first))
    assert request.operation=='inspect'
    assert request.command['operation']=='inspect'
    successor=service.authorize_job(first_job(system,second))
    assert successor.operation=='inspect' and successor.authority==request.authority


@pytest.mark.parametrize('plane',['transport','relay'])
def test_two_pending_inspections_bound_new_outbox_and_retries_remain_idempotent(system,plane):
    _,_,_,_,submit,_=configured(system,plane)
    first=submit('one',True);submit('two',True);before=job_count(system)
    with pytest.raises(DomainError,match='Inspection window is full') as error:submit('three',True)
    assert error.value.code=='conflict'
    assert job_count(system)==before
    assert submit('one',True)==first
    assert job_count(system)==before


@pytest.mark.parametrize('plane',['transport','relay'])
@pytest.mark.parametrize('status',['succeeded','failed','cancelled','outcome-unknown','needs_attention'])
def test_newer_terminal_inspection_never_reauthorizes_the_predecessor(system,plane,status):
    service,_,_,_,submit,_=configured(system,plane)
    first=submit('one',True);second=submit('two',True)
    with system.store.engine.begin() as c:
        c.execute(update(repository.jobs).where(repository.jobs.c.id.in_([o['operationId'] for o in second['operations']])).values(status=status))
    with pytest.raises(DomainError):service.authorize_job(first_job(system,first))


@pytest.mark.parametrize('plane',['transport','relay'])
def test_a_completed_slot_does_not_make_two_generations_old_work_current(system,plane):
    service,_,_,_,submit,_=configured(system,plane)
    first=submit('one',True);second=submit('two',True)
    with system.store.engine.begin() as c:
        c.execute(update(repository.jobs).where(repository.jobs.c.id.in_([o['operationId'] for o in second['operations']])).values(status='failed'))
    third=submit('three',True)
    with pytest.raises(DomainError):service.authorize_job(first_job(system,first))
    assert service.authorize_job(first_job(system,third)).operation=='inspect'


@pytest.mark.parametrize('plane',['transport','relay'])
def test_overlapped_inspections_keep_current_controller_revocation_checks(system,plane):
    service,_,workload,_,submit,_=configured(system,plane)
    first=submit('one',True);submit('two',True)
    system.workloads.repository.revoke(workload['id'])
    with pytest.raises(DomainError):service.authorize_job(first_job(system,first))


def test_partial_pair_failure_denies_predecessor_and_keeps_the_occupied_slot(system):
    service,_,_,_,submit,_=configured(system,'transport')
    first=submit('one',True);second=submit('two',True)
    with system.store.engine.begin() as c:
        c.execute(update(repository.jobs).where(repository.jobs.c.id==second['operations'][0]['operationId']).values(status='failed'))
    with pytest.raises(DomainError):service.authorize_job(first_job(system,first))
    with pytest.raises(DomainError,match='Inspection window is full'):submit('three',True)


@pytest.mark.parametrize('plane',['transport','relay'])
def test_inventory_advertises_the_bounded_window_only_as_control_metadata(system,plane):
    service,value,workload,_,_,_=configured(system,plane)
    if plane=='transport':
        from platform_backend.modules.network.transport_controller import ControllerTransports
        inventory=ControllerTransports(system.service).inventory(workload)
    else:inventory=service.inventory(workload)
    assert inventory['inspectionWindow']=={'protocol':'overlapping-inspections-v1','maxPending':2}


@pytest.mark.parametrize('plane',['transport','relay'])
def test_admission_does_not_wait_on_a_previous_job_finalizer(system,plane):
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy import select
    _,_,_,_,submit,_=configured(system,plane)
    first=submit('one',True)
    with ThreadPoolExecutor(max_workers=1) as pool,system.store.engine.connect() as writer:
        writer.execute(select(repository.jobs).where(repository.jobs.c.id==first['operations'][0]['operationId']).with_for_update())
        try:
            second=pool.submit(submit,'two',True).result(5)
            assert second['probeId']!=first['probeId']
        finally:writer.rollback()


@pytest.mark.parametrize('plane',['transport','relay'])
def test_successor_failure_commit_denies_predecessor_without_cross_job_locking(system,plane):
    from concurrent.futures import ThreadPoolExecutor
    service,_,_,_,submit,_=configured(system,plane)
    first=submit('one',True);second=submit('two',True)
    job=first_job(system,first)
    with ThreadPoolExecutor(max_workers=1) as pool,system.store.engine.connect() as writer:
        writer.execute(update(repository.jobs).where(repository.jobs.c.id==second['operations'][0]['operationId']).values(status='failed'))
        try:
            # The failure has not committed; the old check remains a read-only
            # inspection of the same grant, without blocking on the job writer.
            assert pool.submit(service.authorize_job,job).result(5).operation=='inspect'
            writer.commit()
        finally:writer.rollback()
    with pytest.raises(DomainError):service.authorize_job(job)
