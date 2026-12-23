"""Official API source policy. Shares rendering/model/publishing mechanics only.

API receipts replace visual source observation, never human confirmation. The
retained v1/v2 policies and browser evidence cannot be converted into this grant.
"""
from .errors import HubError
from .machine_tweets_v2 import MachineTweetsV2

VERSION='machine-tweet-v3-api'
KIND='dynamic_website_machine_v3_api'
SCOPE=['official_full_text','official_static_photos','official_reply_parent']
REFERENCE_VERSION='machine-tweet-v4-api-relations'
REFERENCE_SCOPE=[*SCOPE,'official_quoted_post','official_reply_and_quote']


class MachineTweetsAPI(MachineTweetsV2):
    version=VERSION
    kind=KIND
    model_contract_version='model-text-contract-v6'
    policy_filename='machine-tweet-policy-api-v1.json'
    content_scope=SCOPE
    render_folder='machine-api-v1'
    render_script='render_machine_official.mjs'
    render_source_version='machine-render-source-evidence-api-v1'
    render_model_version='machine-render-model-evidence-api-v1'
    render_ticket_version='machine-render-authorization-api-v1'
    render_report_version='machine-render-api-v1'
    render_result_filename='machine-render-api-result.json'

    def policy(self):
        value=super().policy()
        if value.get('source_authority')!='x-v2-official':
            raise HubError('MACHINE_OFFICIAL_SOURCE_POLICY_INVALID')
        return value

    def source(self,job,*,require_fresh=True):
        from .source_receipts import SourceReceipts
        if job.get('payload',{}).get('source_api')!='x-v2-official':
            raise HubError('MACHINE_OFFICIAL_SOURCE_REQUIRED')
        source=SourceReceipts(self.settings,self.store).assess_official(job,require_fresh=require_fresh)
        if source['proof'].get('source_live_verified') is not True:
            raise HubError('MACHINE_OFFICIAL_LIVE_SOURCE_REQUIRED')
        return source

    def _render_source_metadata(self,raw,node):
        if raw.get('source_api')!='x-v2-official' or node.get('screenshot') is not None:
            raise HubError('MACHINE_OFFICIAL_SOURCE_REQUIRED')
        # The original schema honestly records that no webpage screenshot exists.
        raw['source_screenshot_file']=None
        raw['source_screenshot_captured_at']=None
        return {'source_screenshot':None,'source_authority':'x-v2-official'}

    def _media_caption(self):
        return '\n附图来自官方API所列素材；图片内文字未翻译。'

    def _link_card_caption(self,source):
        from adapters.x import is_youtube_live_link_card,native_context_card_notice
        text=('\n推文正文译图；YouTube链接预览缩略图未包含' if
            any(is_youtube_live_link_card(node['source']['post']) for node in source['nodes']) else '')
        native=False
        for node in source['nodes']:
            expected=native_context_card_notice(node['source']['post'])
            if expected is not None:
                if node['role'] not in ('parent','quote','quote_origin') or node['source'].get('native_card_context')!=expected:
                    raise HubError('MACHINE_NATIVE_CONTEXT_CARD_NOTICE_REQUIRED')
                native=True
            elif 'native_card_context' in node['source']:
                raise HubError('MACHINE_NATIVE_CONTEXT_CARD_NOTICE_REQUIRED')
        if native:text+='\n引用节点展示API提供的原帖文字；API未提供原帖卡片内容，译图未包含该卡片。'
        if any(n['role']=='quote_origin' and n['source'].get('animated_context') for n in source['nodes']):
            text+='\n画师静态图已附。更早的动图原帖只展示文字翻译，未收录动图。'
        return text

    def _relation_caption(self,prepared,source):
        return super()._relation_caption(prepared,source)+self._link_card_caption(source)

    def _verify_render_source_metadata(self,actual,node):
        if (actual.get('sourceScreenshot')!={'file':None,'capturedAt':None,'reviewed':False} or
                node['source'].get('source_api')!='x-v2-official' or node.get('screenshot') is not None):
            raise HubError('MACHINE_POLICY_OR_ARTIFACT_INVALID')


def official_reference_graph(source):
    """Recheck the exact typed edges and every supplied node before rendering."""
    try:
        nodes=source['nodes'];primary=nodes[0]['source'];context=primary['reference_context']
        relations=context['relations'];refs=primary['post'].get('referenced_tweets',[])
        direct={'replied_to':'parent','quoted':'quote'}
        expected={direct[ref['type']]:ref['id'] for ref in refs}
        if len(expected)!=len(refs) or not isinstance(relations,list):raise ValueError()
        kind='reply_quote' if len(expected)==2 else 'reply' if 'parent' in expected else 'quote' if expected else 'original'
        byrole={r['role']:r for r in relations}
        for role,relation in byrole.items():
            target=relation['source']['post']
            if (relation['post_id']!=target['id'] or
                    relation['type']!=('replied_to' if role=='parent' else 'quoted')):raise ValueError()
            nested=target.get('referenced_tweets',[])
            if nested:
                if role!='quote' or len(nested)!=1 or nested[0]['type']!='quoted':raise ValueError()
                expected['quote_origin']=nested[0]['id']
        roles=[role for role in ('parent','quote','quote_origin') if role in expected]
        depth=2 if 'quote_origin' in expected else 1
        if (context['version']!='x-official-reference-context-v2' or context['human_review'] is not False or
                context['expansion']!={'max_depth':depth,'complete':True,'unexpanded_relations':[]} or
                context['relationship_type']!=kind or len(set(expected.values())|{primary['post']['id']})!=len(expected)+1 or
                [r['role'] for r in relations]!=roles or [n['role'] for n in nodes]!=['post',*roles]):raise ValueError()
        for node in nodes[1:]:
            role=node['role']
            if byrole[role]['post_id']!=expected[role] or node['source']!=byrole[role]['source']:raise ValueError()
        return context
    except (KeyError,ValueError,TypeError,IndexError,AttributeError):
        raise HubError('MACHINE_OFFICIAL_REFERENCE_GRAPH_INVALID') from None


class MachineTweetsAPIReference(MachineTweetsAPI):
    """Explicit new policy; old API records, models and layouts retain meaning."""
    version=REFERENCE_VERSION
    kind='dynamic_website_machine_v4_api_relations'
    source_record_version='x-official-source-v2'
    model_contract_version='model-text-contract-v7'
    policy_filename='machine-tweet-policy-api-relations-v1.json'
    content_scope=REFERENCE_SCOPE
    node_roles=('post','parent','quote','quote_origin')
    render_folder='machine-api-relations-v2'
    render_script='render_machine_official_relations.mjs'
    render_source_version='machine-render-source-evidence-api-v2'
    render_model_version='machine-render-model-evidence-api-v2'
    render_ticket_version='machine-render-authorization-api-v2'
    render_report_version='machine-render-api-v2'
    render_result_filename='machine-render-api-v2-result.json'

    def _model_proof(self,parent,node,entry):
        proof,quality=super()._model_proof(parent,node,entry)
        child=self._node_job(parent,node,entry)
        rows=[self.store.query('SELECT contract_version FROM model_call_receipts WHERE request_key=?',(key,)) for key in proof['request_keys']]
        if (child['result'].get('translation_contract_version') not in (self.model_contract_version,'model-text-contract-v9','model-text-contract-v10','model-text-contract-v11') or len(rows)!=2 or
                any(len(r)!=1 or r[0]['contract_version']!=child['result']['translation_contract_version'] for r in rows)):
            raise HubError('MACHINE_REFERENCE_MODEL_CONTRACT_REQUIRED')
        return proof,quality

    def _render_model_metadata(self,child=None):
        return {'contract_version':child['result']['translation_contract_version'] if child else self.model_contract_version}

    def source(self,job,*,require_fresh=True):
        from .source_receipts import SourceReceipts
        if job.get('payload',{}).get('source_api')!='x-v2-official':
            raise HubError('MACHINE_OFFICIAL_SOURCE_REQUIRED')
        source=SourceReceipts(self.settings,self.store).assess_official(job,require_fresh=require_fresh,
            source_version=self.source_record_version)
        if source['proof'].get('source_live_verified') is not True:
            raise HubError('MACHINE_OFFICIAL_LIVE_SOURCE_REQUIRED')
        official_reference_graph(source)
        return source

    def _render_field(self,role):
        if role not in self.node_roles:raise HubError('MACHINE_V2_NODE_ROLE_INVALID')
        return {'post':'post','parent':'post.parent','quote':'post.quoted','quote_origin':'post.quoted.origin'}[role]

    def _render_input(self,prepared,source):
        from copy import deepcopy
        context=official_reference_graph(source)
        if set(prepared)!={n['role'] for n in source['nodes']}:
            raise HubError('MACHINE_OFFICIAL_REFERENCE_GRAPH_INVALID')
        post=prepared['post'];post['quote']=None
        post['sourceQuote']='present' if any(r['role']=='quote' for r in context['relations']) else 'none'
        post['relationship']={'type':context['relationship_type']}
        contexts={}
        for role in ('parent','quote','quote_origin'):
            if role in prepared:
                contexts[role]=prepared[role];contexts[role]['quote']=None
                contexts[role]['sourceQuote']='none';contexts[role]['relationship']={'type':'original'}
        return {'machineSchemaVersion':'official-reference-cards-v2','displayTimezone':'Asia/Shanghai',
                'post':post,'contextPosts':contexts,'reference_context':deepcopy(context)}

    def _render_node(self,item,role):
        return item['post'] if role=='post' else item['contextPosts'][role]

    def _validate_render_relationships(self,item,source):
        context=official_reference_graph(source)
        if (item.get('machineSchemaVersion')!='official-reference-cards-v2' or item.get('reference_context')!=context or
                item['post']['relationship']!={'type':context['relationship_type']} or item['post']['quote'] is not None or
                item['post']['sourceQuote']!=('present' if any(r['role']=='quote' for r in context['relations']) else 'none') or
                set(item['contextPosts'])!={n['role'] for n in source['nodes'][1:]}):raise ValueError()
        for node in source['nodes']:
            actual=self._render_node(item,node['role'])
            if actual['id']!=node['source']['post']['id']:raise ValueError()
            if node['role']!='post' and (actual['relationship']!={'type':'original'} or actual['quote'] is not None or actual['sourceQuote']!='none'):
                raise ValueError()

    def _relation_caption(self,prepared,source):
        kind=official_reference_graph(source)['relationship_type']
        return {'original':'','reply':'\n附回复原帖及主播回复。','quote':'\n附被引用原帖及主播引推。',
                'reply_quote':'\n主播同时回复并引用：分别附回复原帖与被引用原帖。'}[kind]+self._link_card_caption(source)
