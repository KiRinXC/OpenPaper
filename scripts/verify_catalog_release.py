"""Exercise the candidate web app against a disposable repaired database."""
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from fastapi.testclient import TestClient
from openpaper.web import create_app
from openpaper.catalog_repair import load_manifest

db,manifest_file=map(Path,sys.argv[1:])
manifest=load_manifest(manifest_file)
app=create_app(database_path=db,frontend_path=Path('/app/frontend/dist'),config_path=Path('/app/config/venues.json'),auth_user='catalog-test',auth_password='local-test-only',auth_secret='disposable-catalog-verification-secret')
with TestClient(app) as client:
    assert client.get('/api/search').status_code==401
    assert client.post('/api/auth/login',json={'username':'catalog-test','password':'local-test-only'}).status_code==200
    assert client.get('/api/health').status_code==200
    results={}
    for venue in ['NeurIPS','ICML','ICLR','AAAI','S&P','CCS','USENIX Security','NDSS','ISCA','MICRO','HPCA','ASPLOS']:
        response=client.get('/api/search',params={'venue':venue,'year':2026})
        assert response.status_code==200
        body=response.json()
        assert all(p['record_type'] in {'research','position'} for p in body['items'])
        results[venue]=body['total']
    for kind in ['position','student_abstract','journal_presentation','invited_talk','keynote']:
        body=client.get('/api/search',params={'content_type':kind}).json()
        assert body['total']>0 and all(p['record_type']==kind for p in body['items'])
    for venue,count in [('IAAI',74),('EAAI',48)]:
        assert client.get('/api/search',params={'venue':venue,'year':2026,'content_type':'all'}).json()['total']==count
    assert client.get('/api/search',params={'venue':'ASPLOS','year':2026,'year_basis':'presentation'}).json()['total']==168
    for merge in manifest['merges']:
        paper=client.get('/api/papers/'+merge['removed_id'])
        assert paper.status_code==200 and paper.json()['paper_id']==merge['keeper_id']
    assert client.get('/api/favorites').json()['total']==18
    assert client.get('/').status_code==200
    results['default_total']=client.get('/api/facets').json()['total_papers']
    results['favorites']=18
    results['old_aliases_resolved']=len(manifest['merges'])
    print(json.dumps(results,ensure_ascii=False),flush=True)
