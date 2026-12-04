#!/usr/bin/env python3
"""One-off CampaignGround loader: inserts the prepared Dec 12, 2026 runoff
campaigns (Lee SB2, Powell-Lewis SB3, Fields SD14) into the production
Postgres over Railway's private network. Additive only; the demo campaign is
never touched. Idempotent: if a campaign already exists, its counts are
verified and the insert is skipped.
After loading, creates one TEST voter + one TEST volunteer in the Lee
campaign for the go/no-go response-recording test (clearly marked TEST).
Prints a JSON summary line prefixed with LOAD_RESULT and then sleeps so the
deployment logs stay readable before the service is deleted.
"""
import json, os, sys, time, itertools, random

import psycopg2
import psycopg2.extras

BASE = os.path.dirname(os.path.abspath(__file__))
OWNER_EMAIL = 'admin@example.com'
ELECTION_DATE = '2026-12-12T12:00:00Z'

CAMPAIGNS = [
    {'file': 'lee-sb2.json', 'candidateName': 'Vereta Lee',
     'officeSought': 'School Board, District 2', 'district': 'District 2',
     'party': 'Democratic', 'voteGoal': 4390, 'expected': 5034},
    {'file': 'powell-lewis-sb3.json', 'candidateName': 'Carla Powell-Lewis',
     'officeSought': 'School Board, District 3', 'district': 'District 3',
     'party': 'Democratic', 'voteGoal': 3816, 'expected': 3308},
    {'file': 'fields-sd14.json', 'candidateName': 'Cleo Fields',
     'officeSought': 'State Senate, District 14', 'district': 'District 14',
     'party': 'Democratic', 'voteGoal': 4725, 'expected': 9702},
]

_counter = itertools.count(random.randint(0, 100000))

def cuid():
    ts = format(int(time.time() * 1000), 'x')[-8:]
    cnt = format(next(_counter) % 1679616, 'x').rjust(4, '0')[-4:]
    rand = format(random.getrandbits(48), 'x').rjust(12, '0')[-12:]
    return f'c{ts}{cnt}load{rand}'[:25]

def main():
    url = os.environ.get('DATABASE_URL')
    if not url:
        print('LOAD_ERROR: DATABASE_URL not set', flush=True)
        sys.exit(1)
    conn = psycopg2.connect(url, connect_timeout=30)
    conn.autocommit = False
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    cur.execute('SELECT id, email FROM "User" WHERE email = %s', (OWNER_EMAIL,))
    owner = cur.fetchone()
    if not owner:
        print(f'LOAD_ERROR: owner user {OWNER_EMAIL} not found', flush=True)
        sys.exit(1)
    owner_id = owner['id']
    print(f'owner found: {OWNER_EMAIL}', flush=True)

    results = {}
    lee_campaign_id = None
    for spec in CAMPAIGNS:
        cur.execute('SELECT id FROM "Campaign" WHERE "candidateName" = %s AND "officeSought" = %s',
                    (spec['candidateName'], spec['officeSought']))
        existing = cur.fetchone()
        if existing:
            cid = existing['id']
            cur.execute('SELECT count(*) AS n FROM "Voter" WHERE "campaignId" = %s', (cid,))
            n = cur.fetchone()['n']
            results[spec['candidateName']] = {'campaignId': cid, 'voters': n, 'status': 'already-existed'}
            print(f"SKIP {spec['candidateName']}: campaign exists with {n} voters", flush=True)
            if spec['candidateName'] == 'Vereta Lee':
                lee_campaign_id = cid
            continue

        with open(os.path.join(BASE, 'data', spec['file'])) as f:
            members = json.load(f)
        cid = cuid()
        cur.execute(
            'INSERT INTO "Campaign" (id, "candidateName", "officeSought", district, party, '
            '"electionDate", "fundraisingGoalCents", "voteGoal", "createdAt", "updatedAt") '
            'VALUES (%s, %s, %s, %s, %s, %s, 0, %s, now(), now())',
            (cid, spec['candidateName'], spec['officeSought'], spec['district'],
             spec['party'], ELECTION_DATE, spec['voteGoal']))

        precinct_ids = {}
        for (wd, prec) in sorted({(m['wd'], m['prec']) for m in members}):
            pid = cuid()
            precinct_ids[(wd, prec)] = pid
            cur.execute(
                'INSERT INTO "Precinct" (id, name, code, ward, "createdAt", "campaignId") '
                'VALUES (%s, %s, %s, %s, now(), %s)',
                (pid, f'Ward {wd} Precinct {prec}', f'{wd}-{prec}', wd, cid))

        rows = []
        for m in members:
            rows.append((cuid(), m['firstName'], m['lastName'], m['tags'],
                         f"LA Reg #{m['reg']} - Source: LA SOS early voter lists "
                         f"(Nov 3, 2026 final + Dec 12, 2026 cumulative thru Nov 30, 2026)",
                         cid, precinct_ids[(m['wd'], m['prec'])]))
        psycopg2.extras.execute_values(
            cur,
            'INSERT INTO "Voter" (id, "firstName", "lastName", tags, notes, "campaignId", '
            '"precinctId", "createdAt", "updatedAt") VALUES %s',
            rows, template='(%s, %s, %s, %s, %s, %s, %s, now(), now())', page_size=1000)

        cur.execute(
            'INSERT INTO "CampaignMembership" (id, role, "createdAt", "userId", "campaignId") '
            'VALUES (%s, %s, now(), %s, %s) ON CONFLICT ("userId", "campaignId") DO NOTHING',
            (cuid(), 'owner', owner_id, cid))

        cur.execute('SELECT count(*) AS n FROM "Voter" WHERE "campaignId" = %s', (cid,))
        n = cur.fetchone()['n']
        cur.execute('SELECT count(*) AS n FROM "Precinct" WHERE "campaignId" = %s', (cid,))
        np_ = cur.fetchone()['n']
        results[spec['candidateName']] = {'campaignId': cid, 'voters': n, 'precincts': np_,
                                          'expected': spec['expected'], 'status': 'inserted'}
        print(f"LOADED {spec['candidateName']}: {n} voters, {np_} precincts "
              f"(expected {spec['expected']})", flush=True)
        if spec['candidateName'] == 'Vereta Lee':
            lee_campaign_id = cid

    # TEST fixtures in the Lee campaign (clearly marked; not real voters)
    cur.execute('SELECT id FROM "Voter" WHERE "campaignId" = %s AND tags = %s',
                (lee_campaign_id, 'TEST'))
    if not cur.fetchone():
        test_voter_id = cuid()
        cur.execute(
            'INSERT INTO "Voter" (id, "firstName", "lastName", tags, notes, "campaignId", '
            '"createdAt", "updatedAt") VALUES (%s, %s, %s, %s, %s, %s, now(), now())',
            (test_voter_id, 'TEST', 'ZZTEST DO NOT CONTACT', 'TEST',
             'TEST record created 2026-12-03 for the CampaignGround go/no-go test. '
             'Not a real voter. Do not contact.', lee_campaign_id))
        results['testVoterId'] = test_voter_id
        print(f'TEST voter created in Lee campaign: {test_voter_id}', flush=True)
    else:
        cur.execute('SELECT id FROM "Voter" WHERE "campaignId" = %s AND tags = %s',
                    (lee_campaign_id, 'TEST'))
        results['testVoterId'] = cur.fetchone()['id']
        print('TEST voter already exists in Lee campaign', flush=True)

    cur.execute('SELECT id FROM "Volunteer" WHERE "campaignId" = %s AND "firstName" = %s',
                (lee_campaign_id, 'TEST'))
    if not cur.fetchone():
        test_vol_id = cuid()
        cur.execute(
            'INSERT INTO "Volunteer" (id, "firstName", "lastName", role, notes, "campaignId", '
            '"createdAt", "updatedAt") VALUES (%s, %s, %s, %s, %s, %s, now(), now())',
            (test_vol_id, 'TEST', 'Volunteer', 'general',
             'TEST volunteer for the CampaignGround go/no-go test 2026-12-03.', lee_campaign_id))
        results['testVolunteerId'] = test_vol_id
        print(f'TEST volunteer created in Lee campaign: {test_vol_id}', flush=True)
    else:
        cur.execute('SELECT id FROM "Volunteer" WHERE "campaignId" = %s AND "firstName" = %s',
                    (lee_campaign_id, 'TEST'))
        results['testVolunteerId'] = cur.fetchone()['id']

    # Demo campaign integrity check (must be untouched)
    cur.execute('SELECT count(*) AS n FROM "Voter" WHERE "campaignId" = %s',
                ('cmx4osjpd0000p813xba9lnpm',))
    results['demoCampaignVoters'] = cur.fetchone()['n']

    conn.commit()
    print('LOAD_RESULT ' + json.dumps(results), flush=True)
    print('Loader done. Sleeping 900s for log inspection before service deletion.', flush=True)
    time.sleep(900)

if __name__ == '__main__':
    main()
