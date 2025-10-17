#!/usr/bin/env python3
"""
Scheduler — Class A ALAP with hard guard + competition-aware latest-start
- Single BOM, integer production, no overtime, Mon–Fri 8h/day
- Priority when selecting next AVAILABLE job:
    1) forced (must_meet_by present) before normal
    2) higher numeric class (A > B > C)
    3) earliest due date
    4) order_id tie-breaker
- Class A protection:
    • competition-aware latest_start pull (subtract higher-priority / earlier-due loads)
    • if any A has non-positive slack (<= 0 working days), schedule it immediately
- ALAP for Class A:
    • if A has positive slack, prefer to run other work first
    • skip prebuild for A with positive slack (to keep them near due)
- Never aborts: late A orders are logged to Exceptions.csv with a recommended best date.

Outputs: production_plan.csv, assemble_schedule.csv, inventory_plan.csv, order_metrics.csv, Exceptions.csv
"""

import pandas as pd
from datetime import timedelta
import math, os, sys

# ---------------- CONFIG ----------------
ORDERS_FILE = "Sample_orders_csv.csv"
HOURS_PER_DAY = 8.0

# cycle times (hours/unit). E = assembly per finished unit
CYCLE = {'A':4.0, 'B':4.0, 'C':8.0, 'D':8.0, 'E':0.1}

# Single finished-product BOM (E needs:)
BOM = {'A':1, 'B':1, 'C':10, 'D':10}

# class priorities (higher = more important)
CLASS_PRIORITY = {'A':3, 'B':2, 'C':1}
DEFAULT_CLASS = 'C'

# lead-time buffer (working days) for baseline latest_start
LATEST_START_BUFFER_DAYS = 0

# slack safety: treat slack <= this as urgent (0 means exactly just-in-time)
SLACK_URGENT_THRESHOLD = 0  # in working days

# ---------------- HELPERS ----------------
def read_orders(path):
    df = pd.read_csv(path)
    if 'order_id' not in df.columns:
        df['order_id'] = df.index.astype(str)
    if 'qty' not in df.columns:
        raise ValueError("orders CSV must include 'qty'")
    if 'due_date' not in df.columns:
        raise ValueError("orders CSV must include 'due_date' (YYYY-MM-DD)")
    if 'priority_level' not in df.columns:
        df['priority_level'] = 0
    if 'release_date' not in df.columns:
        df['release_date'] = pd.NaT
    else:
        df['release_date'] = pd.to_datetime(df['release_date'], errors='coerce')
    if 'must_meet_by' not in df.columns:
        df['must_meet_by'] = pd.NaT
    else:
        df['must_meet_by'] = pd.to_datetime(df['must_meet_by'], errors='coerce')
    if 'demand_class' not in df.columns:
        df['demand_class'] = DEFAULT_CLASS

    df['due_date'] = pd.to_datetime(df['due_date'], errors='coerce')
    if df['due_date'].isna().any():
        bad = df.loc[df['due_date'].isna(), 'order_id'].tolist()
        raise ValueError(f"Unparsable due_date for orders: {bad}")
    df['qty'] = df['qty'].astype(int)
    df['class_prio'] = df['demand_class'].map(lambda x: CLASS_PRIORITY.get(x, CLASS_PRIORITY.get(DEFAULT_CLASS,1)))
    return df

def is_working_day(d):
    try:
        return pd.to_datetime(d).weekday() < 5
    except Exception:
        return False

def next_working_day(d):
    try:
        base = pd.to_datetime(d).normalize()
        if pd.isna(base): base = pd.to_datetime('today').normalize()
    except Exception:
        base = pd.to_datetime('today').normalize()
    nd = base
    for _ in range(3650):
        nd = nd + timedelta(days=1)
        if nd.weekday() < 5:
            return nd.normalize()
    return pd.to_datetime('today').normalize()

def add_working_days(date_ts, n):
    d = pd.to_datetime(date_ts).normalize()
    if n <= 0: return d
    added = 0
    while added < n:
        d = d + timedelta(days=1)
        if d.weekday() < 5:
            added += 1
    return d

def sub_working_days(date_ts, n):
    d = pd.to_datetime(date_ts).normalize()
    if n <= 0: return d
    subbed = 0
    while subbed < n:
        d = d - timedelta(days=1)
        if d.weekday() < 5:
            subbed += 1
    return d

def working_days_between(start_ts, end_ts_inclusive):
    s = pd.to_datetime(start_ts).normalize()
    e = pd.to_datetime(end_ts_inclusive).normalize()
    if e < s: return 0
    days = 0
    d = s
    while d <= e:
        if d.weekday() < 5:
            days += 1
        d = d + timedelta(days=1)
    return days

def compute_latest_start_from_lead(due_ts, qty):
    """Baseline latest start = (max component days + assembly days + buffer) before due_ts."""
    days_c = []
    for c, units_per in BOM.items():
        total_units = qty * units_per
        total_hours = total_units * CYCLE[c]
        days_c.append(math.ceil(total_hours / HOURS_PER_DAY) if total_hours > 0 else 0)
    comp_days = max(days_c) if days_c else 0
    asm_days = math.ceil(qty * CYCLE['E'] / HOURS_PER_DAY) if qty > 0 else 0
    return sub_working_days(due_ts, comp_days + asm_days + LATEST_START_BUFFER_DAYS)

def projected_available_hours(today_remaining_hours, current_date, due_date):
    """Total available hours from current_date..due_date (inclusive), Mon–Fri, for one resource."""
    base = pd.to_datetime(current_date).normalize()
    due  = pd.to_datetime(due_date).normalize()
    if due < base: return 0.0
    total = float(today_remaining_hours)
    d = base
    while d.date() < due.date():
        d = d + timedelta(days=1)
        if d.weekday() < 5:
            total += HOURS_PER_DAY
    return total

# component -> machine
COMP_TO_MACHINE = {'A':'SM1','B':'SM2','C':'CM1','D':'CM2'}

def order_required_hours(row):
    """Return (req_machine_hours: dict(m->h), req_assembly_hours: float) for full qty."""
    q = int(row['qty'])
    req_m = {'SM1':0.0,'SM2':0.0,'CM1':0.0,'CM2':0.0}
    for c, units in BOM.items():
        units_total = q * units
        m = COMP_TO_MACHINE[c]
        req_m[m] += units_total * CYCLE[c]
    req_a = q * CYCLE['E']
    return req_m, req_a

def required_days_for_order(row):
    """Conservative total working days = max(component days) + assembly days."""
    req_m, req_a = order_required_hours(row)
    comp_days = max(math.ceil(req_m[m]/HOURS_PER_DAY) for m in req_m)
    asm_days  = math.ceil(req_a / HOURS_PER_DAY)
    return comp_days + asm_days

def priority_key(row):
    """Lower tuple = higher priority per your rules."""
    is_forced = 0 if pd.notna(row['must_meet_by']) else 1
    return (is_forced, -int(row['class_prio']), pd.to_datetime(row['due_date']), row['order_id'])

def competing_indices(orders, target_idx):
    """
    Orders that must be satisfied no later than target:
    - strictly higher priority tuple (forced/class/due/id), and
    - target_date <= target's target_date (must finish first).
    """
    tgt = orders.loc[target_idx]
    tgt_key = priority_key(tgt)
    tgt_target = tgt['must_meet_by'] if pd.notna(tgt['must_meet_by']) else tgt['due_date']
    comp = []
    for j in orders.index:
        if j == target_idx: continue
        r = orders.loc[j]
        r_key = priority_key(r)
        r_target = r['must_meet_by'] if pd.notna(r['must_meet_by']) else r['due_date']
        if pd.to_datetime(r_target) > pd.to_datetime(tgt_target):
            continue
        if r_key < tgt_key:  # higher priority
            comp.append(j)
    return comp

def competition_adjusted_shortage_days(orders, target_idx, today, today_mach_left, today_assem_left):
    """
    Shortage days for target considering capacity from today..due MINUS
    the full hour requirements of higher-priority / earlier-due competitors.
    """
    tgt = orders.loc[target_idx]
    due = tgt['must_meet_by'] if pd.notna(tgt['must_meet_by']) else tgt['due_date']

    avail_m = {m: projected_available_hours(today_mach_left.get(m, HOURS_PER_DAY), today, due)
               for m in ['SM1','SM2','CM1','CM2']}
    avail_a = projected_available_hours(today_assem_left, today, due)

    # subtract competing loads
    for j in competing_indices(orders, target_idx):
        r = orders.loc[j]
        req_m_j, req_a_j = order_required_hours(r)
        for m in avail_m:
            avail_m[m] -= req_m_j[m]
        avail_a -= req_a_j

    # requirements for target
    req_m_t, req_a_t = order_required_hours(tgt)

    net_m = {m: max(0.0, avail_m[m]) for m in avail_m}
    net_a = max(0.0, avail_a)

    short_list = [max(0.0, req_m_t[m] - net_m[m]) for m in net_m]
    short_list.append(max(0.0, req_a_t - net_a))
    max_short_hours = max(short_list) if short_list else 0.0
    extra_days = math.ceil(max_short_hours / HOURS_PER_DAY) if max_short_hours > 1e-9 else 0
    return extra_days  # extra working days needed *before today*; slack = -extra_days

def estimate_best_possible_completion_with_competition(orders, target_idx, today):
    """
    Conservative best-possible completion date for target if all higher-priority work
    (due no later than target) is done first.
    """
    tgt = orders.loc[target_idx]
    base = pd.to_datetime(today).normalize()

    # competing totals
    comp_m = {'SM1':0.0,'SM2':0.0,'CM1':0.0,'CM2':0.0}; comp_a = 0.0
    for j in competing_indices(orders, target_idx):
        r = orders.loc[j]
        r_m, r_a = order_required_hours(r)
        for m in comp_m:
            comp_m[m] += r_m[m]
        comp_a += r_a

    tgt_m, tgt_a = order_required_hours(tgt)

    comp_days_each = [math.ceil(comp_m[m]/HOURS_PER_DAY) for m in comp_m] + [math.ceil(comp_a/HOURS_PER_DAY)]
    tgt_days_each  = [math.ceil(tgt_m[m]/HOURS_PER_DAY) for m in tgt_m]  + [math.ceil(tgt_a/HOURS_PER_DAY)]

    finish_dates = [add_working_days(base, dc+dt) for dc,dt in zip(comp_days_each, tgt_days_each)]
    return max(finish_dates).normalize()

# ---------------- SCHEDULER ----------------
def run(orders_df):
    orders = orders_df.copy().reset_index(drop=True)
    n_orders = len(orders)

    # target date (must_meet_by preferred) & baseline latest_start
    orders['target_date']  = orders['must_meet_by'].where(orders['must_meet_by'].notna(), orders['due_date'])
    orders['latest_start'] = orders.apply(lambda r: compute_latest_start_from_lead(r['target_date'], int(r['qty'])), axis=1)
    orders['orig_latest_start'] = orders['latest_start']

    comps = sorted(BOM.keys())
    machine_by_comp = {'SM1':'A','SM2':'B','CM1':'C','CM2':'D'}
    comp_to_machine = {v:k for k,v in machine_by_comp.items()}

    # state
    inventory = {c: 0 for c in comps}
    production_rows, assemble_rows, inventory_rows, metrics_rows, exception_rows = [], [], [], [], []

    # start date: today (or next working day)
    current_date = pd.to_datetime('today').normalize()
    if not is_working_day(current_date):
        current_date = next_working_day(current_date)

    # daily capacities (reset when date changes)
    day_date = None
    daily_mach_left = {'SM1':HOURS_PER_DAY,'SM2':HOURS_PER_DAY,'CM1':HOURS_PER_DAY,'CM2':HOURS_PER_DAY}
    daily_assem_left = HOURS_PER_DAY

    comps_desc = sorted(comps, key=lambda c: CYCLE[c], reverse=True)
    comps_asc  = list(reversed(comps_desc))
    completed = [False]*n_orders

    def available_indices(today):
        idxs = []
        for i in range(n_orders):
            if completed[i]:
                continue
            r = orders.loc[i]
            # forced always available
            if pd.notna(r['must_meet_by']):
                idxs.append(i);
                continue
            # respect release_date
            if 'release_date' in r and not pd.isna(r['release_date']):
                if pd.to_datetime(today) < pd.to_datetime(r['release_date']).normalize():
                    continue
            if pd.to_datetime(today) >= pd.to_datetime(r['latest_start']).normalize():
                idxs.append(i)
        return idxs

    def pick_next(today):
        """
        ALAP + hard guard:
        - If any Class A has slack <= SLACK_URGENT_THRESHOLD, pick the tightest A now.
        - Else, prefer non-A if any exist (keeping A late).
        - Else, pick by priority; among A, tighter slack first.
        """
        avail = available_indices(today)
        if not avail:
            return None

        # compute slack for A (negative = already late pressure)
        a_with_slack = []
        non_a = []
        for ii in avail:
            r = orders.loc[ii]
            if r['demand_class'] == 'A':
                # competition-aware extra days before today; slack = -extra_days
                extra = competition_adjusted_shortage_days(orders, ii, today, daily_mach_left.copy(), daily_assem_left)
                slack = -extra
                a_with_slack.append((ii, slack))
            else:
                non_a.append(ii)

        # Guard: if any A slack <= threshold, run the tightest A immediately
        urgent = [p for p in a_with_slack if p[1] <= SLACK_URGENT_THRESHOLD]
        if urgent:
            # pick the most negative slack first; tie-break by priority tuple
            urgent.sort(key=lambda x: (x[1], priority_key(orders.loc[x[0]])))
            return urgent[0][0]

        # Otherwise keep A near due: pick a non-A if any
        if non_a:
            non_a.sort(key=lambda ii: priority_key(orders.loc[ii]))
            return non_a[0]

        # Only A available with positive slack: pick the one with *smallest* positive slack
        if a_with_slack:
            a_with_slack.sort(key=lambda x: (x[1], priority_key(orders.loc[x[0]])))
            return a_with_slack[0][0]

        return None

    # --------------- MAIN LOOP ---------------
    while not all(completed):
        if pd.isna(current_date): current_date = pd.to_datetime('today').normalize()
        if not is_working_day(current_date):
            current_date = next_working_day(current_date); continue

        if day_date is None or day_date != current_date.date():
            day_date = current_date.date()
            daily_mach_left = {'SM1':HOURS_PER_DAY,'SM2':HOURS_PER_DAY,'CM1':HOURS_PER_DAY,'CM2':HOURS_PER_DAY}
            daily_assem_left = HOURS_PER_DAY

        # 1) competition-aware latest_start pull for Class A (write earlier start if short)
        a_idxs = [i for i in range(n_orders) if (not completed[i] and orders.loc[i,'demand_class']=='A')]
        for ii in a_idxs:
            extra_days = competition_adjusted_shortage_days(orders, ii, current_date, daily_mach_left.copy(), daily_assem_left)
            if extra_days > 0:
                new_latest = sub_working_days(current_date, extra_days)
                if pd.to_datetime(new_latest) < pd.to_datetime(orders.at[ii,'latest_start']):
                    orders.at[ii,'latest_start'] = new_latest

        # 2) choose next job with ALAP + hard guard
        idx = pick_next(current_date)
        if idx is None:
            # nothing available — advance day (keeps A close to due)
            current_date = next_working_day(current_date)
            continue

        r = orders.loc[idx]
        order_id = r['order_id']; qty = int(r['qty'])
        due = r['due_date']; must_by = r['must_meet_by'] if pd.notna(r['must_meet_by']) else None

        remaining = qty
        need_units = {c: qty*BOM[c] for c in comps}

        while remaining > 0:
            if not is_working_day(current_date):
                current_date = next_working_day(current_date); continue
            if day_date is None or day_date != current_date.date():
                day_date = current_date.date()
                daily_mach_left = {'SM1':HOURS_PER_DAY,'SM2':HOURS_PER_DAY,'CM1':HOURS_PER_DAY,'CM2':HOURS_PER_DAY}
                daily_assem_left = HOURS_PER_DAY

            # (1) produce bottlenecks for active order
            for c in comps_desc:
                m = comp_to_machine[c]
                need = max(0, need_units[c] - inventory[c])
                if need <= 0: continue
                max_u = int(daily_mach_left[m] // CYCLE[c])
                make = min(need, max_u)
                if make <= 0: continue
                hrs = make * CYCLE[c]
                daily_mach_left[m] -= hrs
                inventory[c] += make
                production_rows.append({
                    'date': current_date.date(),'machine': m,'component': c,
                    'prod_hours': hrs,'produced_units': make,
                    'for_order': order_id,'for_class': r['demand_class']
                })

            # (2) opportunistic prebuild — skip Class A with positive slack to keep them late
            up = [i for i in range(n_orders) if (not completed[i] and i!=idx)]
            up = [i for i in up if (pd.notna(orders.loc[i,'must_meet_by']) or
                                    pd.to_datetime(current_date) >= pd.to_datetime(orders.loc[i,'latest_start']).normalize())]
            filtered = []
            for oi in up:
                rr = orders.loc[oi]
                if rr['demand_class']=='A':
                    extra = competition_adjusted_shortage_days(orders, oi, current_date, daily_mach_left.copy(), daily_assem_left)
                    slack = -extra
                    if slack > 0:
                        continue  # skip prebuild for A with positive slack
                filtered.append(oi)
            up = sorted(filtered, key=lambda ii: priority_key(orders.loc[ii]))

            up_needs = []
            for oi in up:
                prow = orders.loc[oi]
                if 'release_date' in prow and not pd.isna(prow['release_date']):
                    if pd.to_datetime(current_date) < pd.to_datetime(prow['release_date']).normalize():
                        continue
                needs = {c: max(0, int(prow['qty'])*BOM[c] - inventory[c]) for c in comps}
                up_needs.append((oi, prow, needs))

            for c in comps_desc:
                m = comp_to_machine[c]
                while daily_mach_left[m] >= CYCLE[c] - 1e-9:
                    target = None
                    for (oi, prow, needs) in up_needs:
                        if needs.get(c,0) > 0:
                            target = (oi, prow, needs); break
                    if target is None: break
                    oi, prow, needs = target
                    need_u = int(needs[c])
                    max_u  = int(daily_mach_left[m] // CYCLE[c])
                    make   = min(need_u, max_u)
                    if make <= 0: break
                    hrs = make * CYCLE[c]
                    daily_mach_left[m] -= hrs; inventory[c] += make; needs[c] -= make
                    production_rows.append({
                        'date': current_date.date(),'machine': m,'component': c,
                        'prod_hours': hrs,'produced_units': make,
                        'for_order': prow['order_id'],'for_class': prow['demand_class'],
                        'note':'prebuild'
                    })

            # (3) non-bottlenecks for active order late
            for c in comps_asc:
                m = comp_to_machine[c]
                need = max(0, need_units[c] - inventory[c])
                if need <= 0: continue
                max_u = int(daily_mach_left[m] // CYCLE[c])
                make = min(need, max_u)
                if make <= 0: continue
                hrs = make * CYCLE[c]
                daily_mach_left[m] -= hrs; inventory[c] += make
                production_rows.append({
                    'date': current_date.date(),'machine': m,'component': c,
                    'prod_hours': hrs,'produced_units': make,
                    'for_order': order_id,'for_class': r['demand_class']
                })

            # (4) assembly (integer), respecting release_date
            can_asm = True
            if 'release_date' in r and not pd.isna(r['release_date']):
                if current_date < pd.to_datetime(r['release_date']).normalize():
                    can_asm = False

            if can_asm:
                max_by_inv   = min(inventory[c] // BOM[c] for c in comps)
                max_by_assem = int(daily_assem_left // CYCLE['E'])
                possible     = min(max_by_inv, max_by_assem, remaining)
                if possible > 0:
                    for c in comps:
                        inventory[c] -= possible * BOM[c]
                    assemble_rows.append({
                        'date': current_date.date(),'order_id': order_id,
                        'qty': int(possible),'for_class': r['demand_class']
                    })
                    daily_assem_left -= possible * CYCLE['E']
                    remaining -= possible

            # (5) inventory snapshot
            for c in comps:
                inventory_rows.append({'date': current_date.date(),'component': c,'inventory': int(inventory[c])})

            if remaining > 0:
                current_date = next_working_day(current_date)

        # order complete
        completion = current_date.date()
        metrics_rows.append({
            'order_id': order_id,'qty': qty,
            'completion_date': completion,
            'due_date': due.date(),
            'must_meet_by': must_by.date() if must_by is not None else None,
            'demand_class': r['demand_class'],
            'class_prio': int(r['class_prio']),
            'latest_start_date': orders.loc[idx,'latest_start'].date(),
            'orig_latest_start': orders.loc[idx,'orig_latest_start'].date()
        })
        completed[idx] = True

        # Log Class A lateness instead of aborting
        if r['demand_class']=='A' and pd.to_datetime(completion) > pd.to_datetime(due):
            best_date = estimate_best_possible_completion_with_competition(orders, idx, pd.to_datetime('today').normalize())
            exception_rows.append({
                'order_id': order_id,'demand_class': r['demand_class'],
                'due_date': due.date(),'must_meet_by': must_by.date() if must_by is not None else None,
                'issue': 'Class A completed after due_date',
                'recommended_completion_date': best_date.date(),
                'details': 'Competition-aware estimate; scheduled as late as possible without overtime.'
            })

    # write outputs
    pd.DataFrame(production_rows).to_csv('production_plan.csv', index=False)
    pd.DataFrame(assemble_rows).to_csv('assemble_schedule.csv', index=False)
    pd.DataFrame(inventory_rows).to_csv('inventory_plan.csv', index=False)
    pd.DataFrame(metrics_rows).to_csv('order_metrics.csv', index=False)
    pd.DataFrame(exception_rows, columns=[
        'order_id','demand_class','due_date','must_meet_by','issue',
        'recommended_completion_date','details'
    ]).to_csv('Exceptions.csv', index=False)

    print("Done. Wrote production_plan.csv, assemble_schedule.csv, inventory_plan.csv, order_metrics.csv, Exceptions.csv")

# ---------------- RUN ----------------
if __name__ == '__main__':
    if not os.path.exists(ORDERS_FILE):
        print("Create Sample_orders_csv.csv with columns: order_id, qty, due_date (YYYY-MM-DD), demand_class (A/B/C), optional: release_date, priority_level, must_meet_by")
        sys.exit(1)
    df = read_orders(ORDERS_FILE)
    run(df)
