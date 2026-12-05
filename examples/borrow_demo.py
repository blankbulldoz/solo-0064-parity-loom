"""借片恢复工作流示范：一份三成员只读演练介质，拯救五成员目标的双缺片条带。

剧情按操作者视角逐次推进（全部走真实 HTTP API，介质是真实二进制片段与
SQLite 栅衡目录）：

1. 五成员目标 stripe 0（32 字节块）写入四个逻辑块，锚点逻辑地址 2 的当前
   字节为 ``CUR``；随后删除成员 3、4 在该条带的当前片段 —— 两个未知片段，
   现役单异或校验无法直接重建（读 LBA 2 得到 unrecoverable）。
2. 另建一份三成员、同 32 字节块的演练介质及其自有目录，按发布谱系依次写入：
   LBA2 的旧版本 ``HIST``（旧内容）→ LBA0 的无关同长片 ``IRREL`` →
   LBA2 的当前版本 ``CUR``（与目标当前槽摘要相符）。随后把源介质整树
   置为只读并做指纹清单。
3. 以每批 2 次候选读取的额度逐次扫描：第一批遇到同址旧内容与一个零长候选，
   额度花完，进度落盘、卡在槽 3/4；暂停期间目标发布新条带版本（改写同条带
   另一逻辑块），续扫时已有判定按新版本重新判断；第二批遇到同样长但无关的
   ``IRREL``；第三批读到 ``CUR`` 命中目标槽 3。
4. 借片（复制证据到目标状态根）后用异或方程 + 目录摘要验证槽 4 可恢复；
   显式重判后 apply：写回两片、巡检转 sound、逻辑读回原字节，封存采用记录。
5. 独立复核器重算证据/源/目标方程；另起一个小场景证明“新版本改了锚点内容”
   时已借证据会被作废、apply 被拒绝并继续报告卡住槽位。

用法：
    python3 -m examples.borrow_demo                 # 在 ./.loom-borrow-demo 重建示范
    python3 -m examples.borrow_demo --temp          # 使用全新临时目录
    python3 -m examples.borrow_demo --root /tmp/x    # 指定工作根
    python3 -m examples.borrow_demo --verify-record <adoption.json>
"""

import argparse
import gc
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loom.borrow import SourceMedium, load_session, verify_record_file  # noqa: E402
from loom.geometry import Geometry  # noqa: E402
from loom.service import Array  # noqa: E402

from examples.walk import station  # noqa: E402

TARGET_GEO = Geometry(5, 12, 32)
SOURCE_GEO = Geometry(3, 8, 32)
TARGET_STRIPE = 0
ANCHOR = 2
MISSING_SLOTS = [3, 4]

T_L0 = bytes((0x10 + i) % 256 for i in range(32))
T_L1 = bytes((0x20 + i) % 256 for i in range(32))
CUR = bytes((0x42 + i) % 256 for i in range(32))
T_L3 = bytes((0x30 + i) % 256 for i in range(32))
HIST = bytes((0xA0 + i) % 256 for i in range(32))
IRREL = b'UNRELATED-SAME-LENGTH-FRAGMENT!!'
NEW_L0 = bytes((0x77 + i) % 256 for i in range(32))
CUR2 = bytes((0x55 + i) % 256 for i in range(32))
assert len(IRREL) == 32 and all(len(x) == 32 for x in (T_L0, T_L1, CUR, T_L3, HIST, NEW_L0, CUR2))


def get_json(station_client, route):
    request = urllib.request.Request(f'{station_client.url}/loom-api/{route}')
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def restore_writable(path):
    if not path.exists():
        return
    for candidate in sorted(path.rglob('*'), key=lambda item: len(item.parts), reverse=True):
        try:
            os.chmod(candidate, 0o700 if candidate.is_dir() else 0o600)
        except OSError:
            pass
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def make_readonly(path):
    for candidate in sorted(path.rglob('*'), key=lambda item: len(item.parts), reverse=True):
        try:
            os.chmod(candidate, 0o555 if candidate.is_dir() else 0o444)
        except OSError:
            pass
    os.chmod(path, 0o555)


def ordinal_of(plan, token, member):
    return next(candidate['ordinal'] for candidate in plan
                if candidate['source'].get('token') == token
                and candidate['source'].get('member') == member)


def run_scenario(work, *, verbose=True):
    work = Path(work)
    restore_writable(work)
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    target_dir = work / 'target'
    target2_dir = work / 'target2'
    source_dir = work / 'drill-medium'
    stages = []

    def note(title, **payload):
        stages.append(dict(stage=title, **payload))
        if verbose:
            print(f'[借片示范] {title} ' + json.dumps(payload, ensure_ascii=False)[:600],
                  flush=True)

    # ------------------------------------------------------------ 1. 目标阵列双缺片
    with station(target_dir, TARGET_GEO) as target:
        seed = target.send('write', dict(start=0, blocks=[T_L0.hex(), T_L1.hex(),
                                                          CUR.hex(), T_L3.hex()]))
        assert seed['revision'] == 1
        target.send('write', dict(start=4, blocks=[
            bytes((0x01 + i) % 256 for i in range(32)).hex(),
            bytes((0x02 + i) % 256 for i in range(32)).hex(),
            bytes((0x03 + i) % 256 for i in range(32)).hex(),
            bytes((0x04 + i) % 256 for i in range(32)).hex()]))
        probe_v1 = target.send(f'stripe?index={TARGET_STRIPE}')
        v1_token = probe_v1['version']
        assert probe_v1['state'] == 'sound' and v1_token

        for slot in MISSING_SLOTS:
            fragment = target.file(TARGET_STRIPE, slot)
            assert fragment.is_file()
            fragment.unlink()
        damaged = target.send(f'stripe?index={TARGET_STRIPE}')
        assert damaged['invalid'] == MISSING_SLOTS and damaged['state'] == 'unavailable'
        blocked_read = target.send('read?start=2&count=2', status=409, error='unrecoverable')
        assert blocked_read['details']['stripe'] == TARGET_STRIPE
        note('目标条带双缺片', version=v1_token, invalid=damaged['invalid'],
             active_read_refused=blocked_read['error'])

        # ---------------------------------------------------- 2. 准备三成员只读源介质
        source_array = Array(source_dir, SOURCE_GEO)
        receipt_old = source_array.write(2, [HIST], 0)
        t_old = receipt_old['detail']['versions']['1']
        receipt_irrel = source_array.write(0, [IRREL], None)
        t_irrel = receipt_irrel['detail']['versions']['0']
        receipt_cur = source_array.write(2, [CUR], None)
        t_cur = receipt_cur['detail']['versions']['1']
        del source_array
        gc.collect()
        checkpoint = sqlite3.connect(source_dir / 'loom.sqlite3')
        checkpoint.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        checkpoint.close()

        source_view = SourceMedium(source_dir, label='三成员拆卸演练介质')
        manifest_before = source_view.manifest()
        make_readonly(source_dir)
        assert not os.access(source_dir / 'loom.sqlite3', os.W_OK)
        note('三成员源介质就绪并置只读',
             geometry=SOURCE_GEO.__dict__, files=manifest_before['file_count'],
             tree_sha256=manifest_before['tree_sha256'][:16],
             lineage=dict(old=t_old[:8], unrelated=t_irrel[:8], current=t_cur[:8]))

        # ------------------------------------------------------------ 3. 附加会话
        attached = target.send('borrow/attach', dict(
            source=str(source_dir), stripe=TARGET_STRIPE, address=ANCHOR,
            label='三成员拆卸演练介质'))
        sid = attached['session_id']
        plan = attached['plan']
        ord_hist = ordinal_of(plan, t_old, 0)
        ord_irrel = ordinal_of(plan, t_irrel, 1)
        ord_cur = ordinal_of(plan, t_cur, 0)
        assert (ord_hist, ord_irrel, ord_cur) == (0, 2, 4), \
            (ord_hist, ord_irrel, ord_cur, [(c['ordinal'], c['source']['member'],
                                              c['source']['stripe'], c['source']['lba'],
                                              c['origin']) for c in plan])
        assert len(plan) == 9
        note('借片会话已建立', session=sid, plan_size=len(plan),
             scene_ordinals=dict(old_content=ord_hist, unrelated=ord_irrel, match=ord_cur),
             stuck=[s['slot'] for s in attached['stuck_slots']])

        # --------------------------------------------- 4. 第一批额度 2：旧内容 + 零片
        batch1 = target.send('borrow/scan', dict(session=sid, budget=2))
        assert batch1['cursor'] == 2 and batch1['reads_total'] == 2
        assert batch1['status'] == 'paused_quota'
        assert batch1['plan'][ord_hist]['latest_verdict'] == 'same_address_mismatch'
        assert [item['slot'] for item in batch1['stuck_slots']] == MISSING_SLOTS
        reloaded = load_session(target_dir, sid)
        assert reloaded['cursor'] == 2 and reloaded['status'] == 'paused_quota'
        note('额度第一批用尽并保存进度', budget=2, cursor=batch1['cursor'],
             encounters=[(e['ordinal'], e['verdict']) for e in batch1['last_batch']['evaluated']],
             stuck=[s['slot'] for s in batch1['stuck_slots']], progress_reloadable=True)

        # ------------------------------- 5. 暂停期间目标发布新条带版本（锚点槽内容不变）
        target.file(TARGET_STRIPE, 3).write_bytes(CUR)
        target.file(TARGET_STRIPE, 4).write_bytes(T_L3)
        revision_now = target.send('orient')['revision']
        target.send('write', dict(start=0, blocks=[NEW_L0.hex()], expected=revision_now))
        probe_v2 = target.send(f'stripe?index={TARGET_STRIPE}')
        v2_token = probe_v2['version']
        assert v2_token != v1_token
        target.file(TARGET_STRIPE, 3).unlink()
        target.file(TARGET_STRIPE, 4).unlink()
        probe_v2_again = target.send(f'stripe?index={TARGET_STRIPE}')
        assert probe_v2_again['version'] == v2_token and probe_v2_again['invalid'] == MISSING_SLOTS
        note('目标发布新条带版本（槽3/4 字节未变）', old_version=v1_token[:12],
             new_version=v2_token[:12], revision=probe_v2_again['written_revision'])

        # ----------------------------- 6. 第二批额度 2：旧证据按新版重判 + 无关同长片
        batch2 = target.send('borrow/scan', dict(session=sid, budget=2))
        rejudge1 = batch2['last_rejudgement']
        assert rejudge1['version_changed'] is True
        assert rejudge1['from_token'] == v1_token and rejudge1['to_token'] == v2_token
        assert rejudge1['candidates_rejudged'] == 2
        assert batch2['plan'][ord_hist]['latest_verdict'] == 'same_address_mismatch'
        assert batch2['plan'][ord_irrel]['latest_verdict'] == 'other_address_mismatch'
        assert batch2['cursor'] == 4 and batch2['status'] == 'paused_quota'
        assert [s['slot'] for s in batch2['stuck_slots']] == MISSING_SLOTS
        note('续扫：旧证据按新版本重判，遇无关同长片',
             rejudged=rejudge1['candidates_rejudged'],
             encounters=[(e['ordinal'], e['verdict']) for e in batch2['last_batch']['evaluated']],
             unrelated=dict(ordinal=ord_irrel, lba=0, length=32),
             stuck=[s['slot'] for s in batch2['stuck_slots']])

        # ------------------------------------------------------- 7. 第三批：命中相符片
        batch3 = target.send('borrow/scan', dict(session=sid, budget=2))
        assert batch3['status'] == 'match_found'
        assert batch3['match']['ordinal'] == ord_cur
        assert batch3['match']['slot'] == 3 and batch3['match']['target_token'] == v2_token
        assert batch3['plan'][ord_cur]['latest_verdict'] == 'match'
        note('遇到与目标当前内容相符的源片段', ordinal=ord_cur,
             source=dict(member=0, stripe=1, token=t_cur[:12], lba=ANCHOR),
             target_slot=3, digest=batch3['match']['digest'][:16])

        # ------------------------------------------------- 8. 借片并验证其余缺片
        adopted = target.send('borrow/adopt', dict(session=sid, candidate=ord_cur))
        adoption = adopted['adoption']
        assert adoption['active'] is True
        verification = adoption['remaining_verification']
        assert len(verification) == 1
        assert verification[0]['slot'] == 4 and verification[0]['match'] is True
        assert verification[0]['recoverable'] is True
        assert [s['slot'] for s in adopted['stuck_slots']] == []
        note('借到一片并验证另一缺片可由异或恢复',
             borrowed=dict(ordinal=ord_cur, target_slot=3, sha256=adoption['adopted_fragment']['sha256'][:16]),
             remaining=dict(slot=4, predicted_digest=verification[0]['predicted_sha256'][:16],
                            catalog_digest=verification[0]['catalog_digest'][:16], match=True))

        recheck = target.send('borrow/rejudge', dict(session=sid))
        assert recheck['rejudgement']['version_changed'] is False

        # ------------------------------------------------- 9. 写回目标并封存采用记录
        record = target.send('borrow/apply', dict(session=sid))
        assert record['record_schema'] == 'parity-loom-borrow-record/1'
        assert record['apply']['post_probe']['state'] == 'sound'
        assert record['source']['readonly_attestation']['manifest_unchanged'] is True
        # apply 返回记录本体；封存路径以持久化会话 state 中的 record.path 为准。
        state_after = get_json(target, f'borrow/state?session={sid}')
        record_path = Path(state_after['record']['path'])
        assert record_path.is_file()
        readback = target.send('read?start=2&count=2')['blocks']
        assert readback[0]['hex'] == CUR.hex() and readback[0]['source'] == 'direct'
        assert readback[1]['hex'] == T_L3.hex() and readback[1]['source'] == 'direct'
        receipts = target.send('events?after=0&limit=100')['items']
        assert any(item['kind'] == 'borrow_adopt' for item in receipts)
        note('借片投用完成并封存记录', record_path=str(record_path),
             post_probe=record['apply']['post_probe']['state'],
             readback=[b['hex'][:16] for b in readback],
             receipt_seq=record['apply']['receipt_seq'],
             source_unchanged=record['source']['readonly_attestation']['manifest_unchanged'])

        # ------------------------------------------------- 10. 独立复核封存记录
        verification_report = verify_record_file(record_path)
        assert verification_report['verified'], verification_report
        note('采用记录独立复核通过',
             checks=[(c['name'], c['ok']) for c in verification_report['checks']])

    # ----------------------------- 11. 新版本改写锚点内容：已有借片证据必须作废重判
    with station(target2_dir, TARGET_GEO) as target2:
        target2.send('write', dict(start=0, blocks=[T_L0.hex(), T_L1.hex(),
                                                   CUR.hex(), T_L3.hex()]))
        for slot in MISSING_SLOTS:
            target2.file(TARGET_STRIPE, slot).unlink()
        attached2 = target2.send('borrow/attach', dict(
            source=str(source_dir), stripe=TARGET_STRIPE, address=ANCHOR,
            label='版本失效重判示范'))
        sid2 = attached2['session_id']
        ord_cur2 = ordinal_of(attached2['plan'], t_cur, 0)
        scan2 = target2.send('borrow/scan', dict(session=sid2, budget=16))
        assert scan2['match']['ordinal'] == ord_cur2 and scan2['match']['slot'] == 3
        adopted2 = target2.send('borrow/adopt', dict(session=sid2, candidate=ord_cur2))
        assert adopted2['adoption']['remaining_verification'][0]['match'] is True

        target2.file(TARGET_STRIPE, 3).write_bytes(CUR)
        target2.file(TARGET_STRIPE, 4).write_bytes(T_L3)
        revision2 = target2.send('orient')['revision']
        target2.send('write', dict(start=ANCHOR, blocks=[CUR2.hex()], expected=revision2))
        v2b_token = target2.send(f'stripe?index={TARGET_STRIPE}')['version']
        target2.file(TARGET_STRIPE, 3).unlink()
        target2.file(TARGET_STRIPE, 4).unlink()

        rejudge2 = target2.send('borrow/rejudge', dict(session=sid2))
        rj2 = rejudge2['rejudgement']
        assert rj2['version_changed'] is True and rj2['to_token'] == v2b_token
        assert any(item['ordinal'] == ord_cur2 and item['slot'] == 3
                   for item in rj2['evidence_invalidated']), rj2
        state2 = get_json(target2, f'borrow/state?session={sid2}')
        assert state2['status'] == 'evidence_invalidated'
        assert [s['slot'] for s in state2['stuck_slots']] == MISSING_SLOTS
        target2.send('borrow/apply', dict(session=sid2), status=409,
                     error='borrow_evidence_stale')
        note('新版本改写锚点：旧借片证据作废，apply 被拒并报告卡住槽',
             new_version=v2b_token[:12], invalidated=rj2['evidence_invalidated'],
             stuck=[s['slot'] for s in state2['stuck_slots']], apply_refused='borrow_evidence_stale')

    report = dict(
        ok=True,
        workflow='borrow-demo',
        work_dir=str(work),
        record_path=str(record_path),
        tokens=dict(target_v1=v1_token, target_v2=v2_token,
                    source_old=t_old, source_unrelated=t_irrel, source_current=t_cur),
        scene_order=dict(old_content=ord_hist, unrelated=ord_irrel, matching=ord_cur),
        stages=stages,
        adoption_record=record,
        record_verification=verification_report,
    )
    if verbose:
        print('[借片示范] 全部断言通过；采用记录：' + str(record_path), flush=True)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', type=Path, default=None, help='示范工作根（默认 ./.loom-borrow-demo）')
    parser.add_argument('--temp', action='store_true', help='使用全新临时目录')
    parser.add_argument('--verify-record', type=Path, default=None,
                        help='只复核一份封存采用记录并退出')
    parser.add_argument('--quiet', action='store_true', help='只输出最终 JSON')
    args = parser.parse_args(argv)

    if args.verify_record is not None:
        result = verify_record_file(args.verify_record)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['verified'] else 1

    if args.root is not None:
        work = args.root
    elif args.temp:
        work = Path(tempfile.mkdtemp(prefix='loom-borrow-demo-'))
    else:
        work = Path('.loom-borrow-demo').resolve()
    report = run_scenario(work, verbose=not args.quiet)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
