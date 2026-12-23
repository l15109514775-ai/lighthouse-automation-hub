"""Read-only inventory of the Lighthouse SQLite contract, including receipt guards.

No Store initialization, no execution of SQL files, no API calls. The pinned
fingerprints are rebuilt and verified by tests on an isolated in-memory DB.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

BASELINE = 'lighthouse-core-001-020'
UNRECORDED = (18, 19)
RECORDED = (*range(1, 18), 20)
GUARDED = {'publications', 'delivery_history', 'jobs', 'youtube_acquisition_access', 'schema_migrations'}
# BEGIN GENERATED REFERENCE
OBJECTS = {
    'table:schema_migrations': (1, '6026975f0e2ef256c4a594d42fd8f20deef59c7883fa1c5c4681c09616b4ae60'),
    'table:jobs': (1, '854c2d07dabe23211ab1732f986be826a895dfa7923ecda1f2030a0a28b6af20'),
    'index:sqlite_autoindex_jobs_1': (1, '3d308552b3b761a9c7ad5d6b81987caa621e9bbd20ffa1449715a3b0d1bafc63'),
    'index:sqlite_autoindex_jobs_2': (1, '3d308552b3b761a9c7ad5d6b81987caa621e9bbd20ffa1449715a3b0d1bafc63'),
    'index:jobs_due': (1, '4adb362845e350b4e32caa4da2b7fd082b38f8e879e1d20fbe63b36c21215e84'),
    'table:pipelines': (1, 'ff84cc7eadac88d20261177a997a3e4866be065de0a5e9e745523ab84c6aa8fe'),
    'index:sqlite_autoindex_pipelines_1': (1, 'ee423fad69452e1078f9bf51b1e932e29829d4cfe9c3a086fb3b6444264dfba1'),
    'table:publications': (1, '3d2d2f2f80565347937b60c16abea8fe581b721a4fce7de951997dc489f969b4'),
    'index:sqlite_autoindex_publications_1': (1, 'a1aebce488c828521131e6472e349b6ab889b6194b1a2ddd4f9d7ca640ec0505'),
    'index:sqlite_autoindex_publications_2': (1, 'a1aebce488c828521131e6472e349b6ab889b6194b1a2ddd4f9d7ca640ec0505'),
    'table:api_calls': (1, '38a8e9f478b95b32986b5886ab5d1cea45e478c122afcb539a47272cb2721a5f'),
    'index:sqlite_autoindex_api_calls_1': (1, '1db2a81ac1e0257608f11e7ddf2f42487f50c45a77222df56a304f9e8feec226'),
    'index:api_usage': (1, '348b1572b53c8dfb221f9345658d9f8d34636b2ffdf9aaa5cb213cfdf361bef1'),
    'table:events': (1, '3771df3099b4e6343a971a7b17528b29f137a69118e68bb8a7be9a71fb4a1cdd'),
    'index:sqlite_autoindex_events_1': (1, 'd89306c78c4ac0886b1e3988d07803a65cddf1453363dcc6dc16726f0e2ee23a'),
    'table:event_dedup': (1, 'fa129f6828ba48f5916f6f6246869a88c9e7d35b87de9c954061ea66ae1944d2'),
    'index:sqlite_autoindex_event_dedup_1': (1, 'ffd081291c401263ef50d35d4d514a6122267b5f908a4f6c540539fa0396b056'),
    'table:audit': (1, '42d0fbec99f561685cceb7efcc9cff285b2e73eff3b70a64c00154c397e883f4'),
    'table:schedules': (1, '8a55b546497043140d038653ff252a4d46633864e6220d3c2984631a005c710d'),
    'index:sqlite_autoindex_schedules_1': (1, '4647c4f0bbcc1862ab78ea9374ebe3ce8c6971ba4d436c8910a7e1cca8fb741e'),
    'table:heartbeats': (1, 'fc5bc198aebaddde47307be40f0882c5b4f9fa87cf9e49827a4344cab9f7e9c2'),
    'index:sqlite_autoindex_heartbeats_1': (1, '279f2c7c9453dde0dca34f5c63beaa6b968b56d72587552ff561cc43fa124b98'),
    'table:subscriptions': (1, 'c4a500a55243eed6513c4c4a94679322eeafd7c217ad93c1aaeb7a248ccef421'),
    'index:sqlite_autoindex_subscriptions_1': (1, 'f1fd470be2025ce709bcc13c5c3a30f28d9678d30703c54c29f3211c39987584'),
    'table:deliveries': (1, '9782b0a6b22d3a4271000bee611f0b9e695f411cffe39421daa6ce4f2c524413'),
    'index:sqlite_autoindex_deliveries_1': (1, 'df6aa4e68fc7c8c3acde2a984ca4c77652205dad4dd27f8d133875b49508e269'),
    'table:model_requests': (2, '4a9e4d57a5a12a18d0e2eb6487b99144c8165319ce9d8acbab5db1ff9ad7e50e'),
    'index:sqlite_autoindex_model_requests_1': (2, '7b715a1714678b001b8beefa38318abe5e0986dda01862b96146c4165e6f1521'),
    'table:source_cursors': (2, '4ae06baaa7a15eaa5db09a2bd146a6329d2f11d7e4de2b8dbdb2098d5f40eb31'),
    'index:sqlite_autoindex_source_cursors_1': (2, 'd023427d423066162ce4388fa30ec1ace25eb864e61792de4c429de9e232d603'),
    'table:publication_reviews': (3, '5e51e78f04131b376828da54f09fa385f1bfaee7b665258312b3ce7a7f7bc23d'),
    'index:sqlite_autoindex_publication_reviews_1': (3, '151685c47c4265e31075585b7ff5a5363ffbee2aff2355045840c00c0a08dc8a'),
    'table:api_usage_details': (4, '5ec2810915c4e8366e76b1d67a271cc5f2a84ca22933d50c984f8779c4930833'),
    'index:sqlite_autoindex_api_usage_details_1': (4, 'd9ad30d5de084f2e7596163a67d49cac84b8ee86b14e6c3e1da7f3afe2197e6d'),
    'table:youtube_videos': (5, '5b6764ecdccdd6cf8cc07e79df8370223202ea46609c9d62d7d513923267b311'),
    'index:sqlite_autoindex_youtube_videos_1': (5, 'ec2e2c170aca05c383203e7c647de4bb8d17ff5f8856f5fc2e78b8f5be623116'),
    'index:youtube_open': (5, '5c5ef5464570710ed2ce81a4292deedd0af8e38166a9a64850685f9113e6c2bc'),
    'table:source_polls': (5, 'd6a4981984a7bdcfef1e9aa88c3cb069bd329d52a45db13dcbf62df4e31b536d'),
    'index:sqlite_autoindex_source_polls_1': (5, 'c280ffc2df22533f2e0702cf376074159af94c3f1331de0a9a847331faf8b3cf'),
    'table:bilibili_accounts': (6, '4d7009fafd4b0562c2855f67de726cc51586ef5bace09e5250537e07a0ba8792'),
    'index:sqlite_autoindex_bilibili_accounts_1': (6, 'f18057d8f386ee915f53e25a9b0ae27055a73aac83d2d0bd323204ebeb103899'),
    'table:bilibili_uploads': (6, '88cf6f44c2c7dd5ecdb30684354503545e3a2980d3407855502d3dbfae8512f2'),
    'index:sqlite_autoindex_bilibili_uploads_1': (6, '662a3202ecc4d63fde6f60cfb8dc91ef31dcd2efe6315862701a09079d94b045'),
    'table:bilibili_parts': (6, '953e6f46c84e5f3fffd0e20ef94e34576d76cbcf1da82824bc4330fbbd010436'),
    'index:sqlite_autoindex_bilibili_parts_1': (6, '1414322f8231c48c563f03f3233d176567470b6e4b3db128b47e98fc088d5ff2'),
    'table:video_review_requests': (7, '9df266e294c0af8244a94369688726da5be340d8fffe78d474627ea3b2eba871'),
    'index:sqlite_autoindex_video_review_requests_1': (7, 'b02d41b356eacf1bfb13e3ce6360fe0690e7702fe0faf9a8a13e2bc81adb7dc1'),
    'index:one_pending_video_review': (7, 'f4b8e743af4460cabe1a63932a90e7faa9813ae087d3b85c4cc895a273bbcf11'),
    'table:video_review_bindings': (7, 'd434dfdf07e84afd67e2935f8707b7d498fc2ca8f6254d3824baa6905079de39'),
    'index:sqlite_autoindex_video_review_bindings_1': (7, '041a983e3d17631c2983aad1ee5259d487e3f019a8054f9c4a0af36568beacd6'),
    'index:sqlite_autoindex_video_review_bindings_2': (7, '041a983e3d17631c2983aad1ee5259d487e3f019a8054f9c4a0af36568beacd6'),
    'table:video_review_decisions': (7, 'baa2cab151d6104c45f38c8bef6dd31d2e72bf6a03c404fccf2b82dadcec0559'),
    'index:sqlite_autoindex_video_review_decisions_1': (7, '3cd556e86dd1e867677e325d04eabf60f47b73eca4b85bb356f5e7f982293c21'),
    'table:bilibili_credentials': (8, '342e72cdd8ecb5ef122e1b2923fe04dcde07fc066b22e40d0ecde8bd6e41f1a3'),
    'index:sqlite_autoindex_bilibili_credentials_1': (8, 'd6e78442a3a0857d029dfada7a94d21644c3c82e27a911677bd981a006337a4d'),
    'table:bilibili_token_refreshes': (8, 'feccd7949fd8d5e90f47d6b6c0897ebab735604980bdcf45675c90a8154874e9'),
    'index:sqlite_autoindex_bilibili_token_refreshes_1': (8, 'a99740424f478a5580c5cc096aae7fc56fb19daa148d909417d0c017dcfc7314'),
    'index:sqlite_autoindex_bilibili_token_refreshes_2': (8, 'a99740424f478a5580c5cc096aae7fc56fb19daa148d909417d0c017dcfc7314'),
    'index:sqlite_autoindex_bilibili_token_refreshes_3': (8, 'a99740424f478a5580c5cc096aae7fc56fb19daa148d909417d0c017dcfc7314'),
    'table:source_http_receipts': (9, '5f0eff04583ee9d8bb85684759648455df67cc326cdd37a4b8f2b9e5ad652ee4'),
    'index:sqlite_autoindex_source_http_receipts_1': (9, 'f966d12dab204290962f1cfb47c1cb34e86bf2c6b5eeec27fc9dfd1b53bc5ec4'),
    'table:tweet_source_bindings': (9, '0e6424b2b4816164aeb21ed241228f0eab9df6d09aecf4a7f4b8d5c18e220f12'),
    'index:sqlite_autoindex_tweet_source_bindings_1': (9, 'f498076add8ec2304f0b7a6084d4dbe2b285fd0db045bb0c0467a13d9f63cc55'),
    'index:sqlite_autoindex_tweet_source_bindings_2': (9, 'f498076add8ec2304f0b7a6084d4dbe2b285fd0db045bb0c0467a13d9f63cc55'),
    'index:tweet_receipts_by_job': (9, '6af8a4f2bfb9166ccc3f1e494808c45dd12b703493ae0bd010ab69690764f4c2'),
    'table:tweet_review_requests': (10, 'f6a8d488f16a09a4b7409c53de52286fb1c5eceb5b4a389b05a83cfc9d7deaf7'),
    'index:sqlite_autoindex_tweet_review_requests_1': (10, 'b7903f4e6e697d9128a1b0aced59a5046c88cb7de688ef7f1ed05e201c5d3f56'),
    'index:one_pending_tweet_review': (10, '1d49ad5f31581e88f84f86dec1c6527ca83a786330ef653893e2739a0e006c78'),
    'table:tweet_review_bindings': (10, '297a8f486b5acf7b304f793916b85f898fff488e3b414a14fbf2712107f2188f'),
    'index:sqlite_autoindex_tweet_review_bindings_1': (10, '6ea29687e4b2d7ca7b30a4b04bdd0af0116ecfeed478bc89c9e0687a70e9aaff'),
    'index:sqlite_autoindex_tweet_review_bindings_2': (10, '6ea29687e4b2d7ca7b30a4b04bdd0af0116ecfeed478bc89c9e0687a70e9aaff'),
    'table:tweet_review_decisions': (10, '5a2062e3cab87a2fc0f1f1aaef0b322ac03722b7f8779864801c56e45591bade'),
    'index:sqlite_autoindex_tweet_review_decisions_1': (10, 'fbcd763cba2efbb6bba089cfacbd9d493fd7783745943224281d890915c1bc98'),
    'table:model_call_receipts': (11, '0cb8696ffd23da5af6da1da260da71ab9602d69bfb553bcd32a3da8f3aa0b20c'),
    'index:sqlite_autoindex_model_call_receipts_1': (11, 'ab05a2b29e6c10cdc890c6149b9f0a82e133e3c2fea0c4af2f70531f37ef9c5a'),
    'index:sqlite_autoindex_model_call_receipts_2': (11, 'ab05a2b29e6c10cdc890c6149b9f0a82e133e3c2fea0c4af2f70531f37ef9c5a'),
    'index:model_receipts_by_job': (11, 'b2eba7e47c738574a85980a2bbd2103a723fc7fd883224440480d7b5aaaf3837'),
    'table:web_source_bindings': (12, '48d5d64cce34f38cf9d5eb0e4d708658bb96fe8d1cbfc95e4ff5474e2846a10b'),
    'index:sqlite_autoindex_web_source_bindings_1': (12, '50f6fd1ea8366d0a99fe721f9de9af3013fc8a4d5de035a32740fa2daac47b1d'),
    'table:source_tombstones': (13, 'aef927ee8d1df1be7ae46c24b9c892b6822a87c265bf413bda87374ba20b9fe2'),
    'index:sqlite_autoindex_source_tombstones_1': (13, '3e52ad357ba91ffb4c87245d60a1f3c701f797b711e80a74ccea261ac6e4ba97'),
    'table:extended_web_source_bindings': (14, '1550d730c5f326fa3ddd5155e04d615b64cbda4fc4ae876169cc7f21c89b9576'),
    'index:sqlite_autoindex_extended_web_source_bindings_1': (14, '45c0225e4b33e833229ed05139d9a872eeb6d4612c30a469eb9bec951a949ed2'),
    'table:model_request_profiles': (15, 'c40357a60e6f4c31f99b329e53775d52c278ce68ccbf3f3529c175325d350a37'),
    'index:sqlite_autoindex_model_request_profiles_1': (15, '661f6970e531c8071170ad7fd66fdb52d89f19fc7785dcaec3fc292d132276d7'),
    'index:sqlite_autoindex_model_request_profiles_2': (15, '661f6970e531c8071170ad7fd66fdb52d89f19fc7785dcaec3fc292d132276d7'),
    'table:api_resource_usage': (16, '13a0d2413659338ec0a7da535f45d62d5b395a437d72697fbeeeebdfc6ae6b4a'),
    'index:sqlite_autoindex_api_resource_usage_1': (16, '80e8e3466d3821efbc5c3714c553c037f6294e55323dd4ea891e94a447210076'),
    'table:x_cost_observations': (17, '7e5e1b52678bd02e5d3e870cc91f0726a8ee51bd42ea64ffba833cdc7c341dda'),
    'index:sqlite_autoindex_x_cost_observations_1': (17, '9b9e730683012431c2629e8005cb0399475520fcb2bba62574e6e031656a797e'),
    'table:x_cost_events': (17, '65de28ddd49d673a6adfc456653fdd3ad50403e1a6134c439919380e06a15414'),
    'index:sqlite_autoindex_x_cost_events_1': (17, 'd8919df1e7e219dc7aa39a2c7e6396fdc02b4efce2cb9dd949f266858b799da1'),
    'index:x_cost_events_by_call': (17, '2324a102451a795e34a0c1a9c3952ecba2ac46207c45d0da50aae13c40d67cc3'),
    'table:x_cost_calibrations': (17, 'af5c4037094956f9d1169bd9132757b24446eb63289e75251473e48ab6cfd71b'),
    'index:sqlite_autoindex_x_cost_calibrations_1': (17, 'd75bd90f025ac117b84e73131500d97ce7201f3908790685d79dee6613176984'),
    'table:x_cost_control': (17, '7186beb0c929aa1dd3075414c27a86d00a03e27e5906683b1bd22c3f6c8f34f1'),
    'view:x_cost_unique_resources': (17, 'e9ad97720b9ee6979797089102ce08325d6c6b2c477befbb403eee36ac9d2776'),
    'table:youtube_acquisition_access': (18, '8418b667e52b4d9c7cf5d38ceb8d152ab974e02c1202ad331266f5a91a93d70c'),
    'index:jobs_kind_state_updated': (19, 'b79dcb658f2de44cbe80592a9616b49698f662a147b7a73c12f30bc2721ab850'),
    'index:audit_by_target_action': (19, '1504e21f745724343726dbfb58af04201a2eeb9487567f3c6b9c1c101991cf49'),
    'table:delivery_history': (19, '612a9072f2561549035bf58cf10b6219730999e57dd73bcc8c8ca3522e6830af'),
    'index:delivery_history_job': (19, 'a2cc959350775a2310d0c8769cafbbfbcad4dd40d324480af23fedecdbdb220d'),
    'trigger:delivery_job_transition': (19, '13331aa5d3060d35764052ab14c8b50fc30d9793ab041a22b0a78c075e922ff2'),
    'trigger:delivery_publication_created': (19, 'a884b7ab1a1cfddc6e4d05b714aae3e770b290926e241767d25b0635cce454b4'),
    'trigger:delivery_publication_transition': (19, 'f54ef59c9401d78f7e39c686a4e34d8daaccb640e8e6f6d28b9ea71022489c4f'),
    'trigger:delivery_confirmed_receipt_guard': (19, 'c873a068f3dc530a905d68eb67c9f8315d422f9f17f65e6b8bad13b458bffc36'),
    'trigger:receipt_v20_insert_identity': (20, '06544520de77cc34e986ad0d0206bf51814ed3f9a5c159943081bf741f659c0b'),
    'trigger:receipt_v20_update_identity': (20, '857fdb2ed8d881673c17fd880de9ef18886321619c55c455709fedb2ba73b801'),
    'trigger:receipt_v20_protect_identity': (20, '2f5cba6ddddec8d84c7bcd45ebf41c1c4aa88316c731d2ce710d46d4b35ca3fc'),
    'trigger:receipt_v20_protect_delete': (20, '7b4c17f76351c79e83d0ed9b9ddac5a2dd67973b02a3004f13df68c1e944a23a'),
    'trigger:receipt_v20_insert_collision': (20, '9a074a91c656cb2cd7dd2562586465ffa160f6165a149cd74a09ebbae5743328'),
    'trigger:receipt_v20_update_collision': (20, 'fd233dbfe58c5fb068dc94f598ba7f138448946a31b703030e27de3ded385bc7'),
    'trigger:receipt_v20_history_update': (20, 'bdc4f114673a0fc226b3c648da0f435714a1d6c0ba725d78bf04797df9925339'),
    'trigger:receipt_v20_history_delete': (20, '09b2f43674ef1539904d1d2b1ab78f6f41a3d013cf97a7f23f5a5898a9785a88'),
    'trigger:receipt_v20_history_replace': (20, 'a228d5b633f73a333b25598b833e304100cf740d29d3280ce847811c5730dd55'),
}
SCRIPTS = {
    '001_initial.sql': '4cada95a6a14a816f1bb2e09e6f2490144678ba1e8d4ab1e44abf0f0f46e19dd',
    '002_provider_checkpoints.sql': 'bc461eef17740c97e3e65afb0a76d1705384e46e5fd41fb97452d1bf10cadc4a',
    '003_publication_reviews.sql': 'eb8fc179dac369e8668b199a1f3b5ecde337486427818413953c904c7226468f',
    '004_usage_details.sql': '41d3e379a60b3c17783e4d1bdecf3a674310389dad6df4ea1b919e581e6a3c6c',
    '005_youtube_observations.sql': 'fd765cb33086a996dbc5c15da114c25aa88f7bbfdb6c882289027e0b435b4a7f',
    '006_bilibili_uploads.sql': '2e92844d898015069725f4b659d6fbb156d51f296f8fb8773cd66d6cbab9afe3',
    '007_signed_video_reviews.sql': '2f96d8bab2a6090f13b96934aa6faba3f0ebf482a2d259ac12646ffbb1449b17',
    '008_bilibili_tokens.sql': '0e4510026d3d024a11c88976a0b359c7b619488a843d1aada7b5342c3a5c24a9',
    '009_source_receipts.sql': 'd7fde2910d156067fb935ecdeccb0f6a91ffcb10544b0ad2be859a8660592355',
    '010_signed_tweet_reviews.sql': '5a689580655d16ed5dfd5a4ce2e417157b4396f101c29906e8f87e0ed07ab698',
    '011_model_receipts.sql': '487238cbfc663d5b44bba7d20e21ca4439f28ff581b261744f8ee4b85e0ace7f',
    '012_web_machine.sql': '61168ef4b4ab53447508557ddfd1e91a5e97d8123a19d98a84c08f96310c141e',
    '013_source_tombstones.sql': '8dce6e626d8c35b58b8cdb6ee4a7c0d70365afbcb82ea69317278fe14c1527d2',
    '014_extended_web_source.sql': 'dfd5564781e6aaef5cb85a1b47998ddd899a8f953217e3873a992a5ef420bda6',
    '015_model_request_profiles.sql': 'e100495fdf5c286c031cfc071c5d01be0f368302b2bfd7730c1d9202206c2122',
    '016_api_resource_usage.sql': 'dccac18865db21930bb917ae7f9a2b70af7e1c1a75f197b21408716d870d2c6d',
    '017_x_utc_cost_ledger.sql': 'ce41799f09a6f13759398cd2f4063cbc00fb3b93f14733a0c09181f047ecd0e9',
    '018_youtube_acquisition_access.sql': '75e3f741c30f68c64aae5e7296f054b3403bdc80668d0b2e1ca454ef049384e9',
    '019_delivery_history.sql': '85167f95e44b32f132d630a3e1c616d1d0233a3947486e1325d22b681dc40a5b',
    '020_receipt_identity.sql': '6279ce36b4614ca031d3bae9580df46270867754751288e73342caaa7e28f3b5',
}
# END GENERATED REFERENCE

# Exclude insignificant whitespace and comments. Quoted content (including
# string literals in trigger predicates), argument order and operators matter.
_TOKENS = re.compile(
    r"""--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'|"(?:[^"]|"")*"|\[[^\]]*\]|"""
    r"""`(?:[^`]|``)*`|[A-Za-z_][\w$]*|\d+|<>|!=|<=|>=|==|\|\||\S""", re.S)


def _digest(kind, table, sql):
    tokens = []
    for token in _TOKENS.findall(sql or ''):
        if token.startswith(('--', '/*')):
            continue
        tokens.append(token.lower() if token[0].isalpha() else token)
    body = json.dumps([kind, table, tokens], ensure_ascii=True, separators=(',', ':'))
    return hashlib.sha256(body.encode('ascii')).hexdigest()


def _catalog(db):
    """Avoid selecting any job, publication, account or credential rows."""
    rows = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE name!='sqlite_sequence'")
    return {kind + ':' + name: (table, _digest(kind, table, sql))
            for kind, name, table, sql in rows if not name.startswith('sqlite_stat')}


def _check_path(path):
    p = Path(path).absolute()
    if p.is_symlink() or any(k.is_symlink() for k in p.parents):
        raise ValueError()
    return p


def _script_digest(file):
    return hashlib.sha256(file.read_bytes().replace(b'\r\n', b'\n')).hexdigest()


def _files(directory):
    if directory is None:
        return {'status': 'not_checked'}
    folder = _check_path(directory)
    if not folder.is_dir():
        raise ValueError()
    missing, changed = [], []
    for name, sha in SCRIPTS.items():
        script = folder / name
        if script.is_symlink():
            changed.append(name)
        elif not script.is_file():
            missing.append(name)
        elif script.stat().st_size > 1_000_000 or _script_digest(script) != sha:
            changed.append(name)
    unlisted = sum(p.name not in SCRIPTS for p in folder.glob('*.sql'))
    return {'status': 'drift' if missing or changed or unlisted else 'ok',
            'missing': missing, 'changed': changed, 'unlisted_count': unlisted}


def _inspect(db):
    current = _catalog(db)
    missing = sorted(OBJECTS.keys() - current.keys())
    changed = sorted(key for key, (_, digest) in current.items()
                     if key in OBJECTS and OBJECTS[key][1] != digest)
    extra = current.keys() - OBJECTS.keys()
    # Dynamic extension tables are normal. Unexpected guards on the protected
    # tables can change the effect of writes and need explicit review.
    extra_guards = sum(key.startswith('trigger:') and current[key][0].lower() in GUARDED for key in extra)
    seen = set()
    invalid = 0
    if 'table:schema_migrations' in current and 'table:schema_migrations' not in changed:
        for version, valid in db.execute(
                "SELECT version, typeof(applied_at)='text' AND length(trim(applied_at))>0 FROM schema_migrations"):
            if type(version) is int and version > 0 and valid:
                seen.add(version)
            else:
                invalid += 1
    seed_ok = False
    if 'table:youtube_acquisition_access' in current and 'table:youtube_acquisition_access' not in changed:
        seed_ok = db.execute(
            "SELECT count(*)=1 AND min(singleton)=1 FROM youtube_acquisition_access").fetchone()[0] == 1
    versions = {}
    for number in range(1, 21):
        required = {key for key, (v, _) in OBJECTS.items() if v == number}
        shape = 'present'
        if required.intersection(changed):
            shape = 'changed'
        elif required.intersection(missing):
            shape = 'absent' if required.issubset(missing) else 'partial'
        elif number == 18 and not seed_ok:
            shape = 'missing_seed'
        recorded = 'recorded' if number in seen else (
            'not_recorded_by_design' if number in UNRECORDED else 'missing')
        versions[f'{number:03d}'] = {'structure': shape, 'ledger': recorded}
    marker_gap = sorted(set(RECORDED) - seen)
    unknown_versions = sorted(seen - set(range(1, 21)))
    trigger_count = sum(key.startswith('trigger:') and key not in missing and key not in changed
                        for key in OBJECTS)
    drift = bool(missing or changed or extra_guards or marker_gap or unknown_versions or invalid or not seed_ok)
    return {
        'status': 'drift' if drift else 'ok',
        'baseline': BASELINE,
        'counts': dict(Counter(key.partition(':')[0] for key in current)),
        'additional_objects': dict(Counter(key.partition(':')[0] for key in extra)),
        'additional_protected_triggers': extra_guards,
        'matching_triggers': trigger_count,
        'missing': missing, 'changed': changed, 'versions': versions,
        'recorded_versions': sorted(seen), 'missing_required_markers': marker_gap,
        'unexpected_versions': unknown_versions, 'invalid_markers': invalid,
        'journal_mode': db.execute('PRAGMA journal_mode').fetchone()[0],
    }


def inventory(database, migrations=None):
    """Compare one WAL-aware snapshot. Optional directory is an independent file audit."""
    try:
        path = _check_path(database)
        if not path.is_file() or any(Path(str(path)+ext).is_symlink() for ext in ('-shm', '-wal', '-journal')):
            raise ValueError()
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True,
                                     timeout=2, isolation_level=None)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            report = _inspect(db)
        report['database_status'] = report['status']
        report['files'] = _files(migrations)
        if report['files']['status'] == 'drift':
            report['status'] = 'drift'
        return report
    except (ValueError, TypeError, OSError, sqlite3.Error):
        return {'status': 'unknown', 'baseline': BASELINE, 'code': 'SCHEMA_INVENTORY_UNAVAILABLE'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, type=Path)
    parser.add_argument('--migrations', type=Path, help='Optional read-only check of SQL file hashes')
    args = parser.parse_args()
    report = inventory(args.db, args.migrations)
    print(json.dumps(report, sort_keys=True, ensure_ascii=True, separators=(',', ':')))
    return {'ok': 0, 'drift': 1, 'unknown': 2}[report['status']]


if __name__ == '__main__':
    raise SystemExit(main())
