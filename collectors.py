"""Small, explicit public-source adapters. Never interpret a failed fetch as a sale."""
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from html.parser import HTMLParser

USER_AGENT = 'PaphosPropertyDesk/1.0 (+local research; one daily check)'
ALLOWED_HOSTS = {'www.centralbank.cy', 'cystatdb.cystat.gov.cy',
                 'portal.dls.moi.gov.cy', 'www.pafilia.com', 'lp.pafilia.com', 'domenicagroup.com', 'www.domenicagroup.com'}
ROBOTS = {}
MAX_BYTES = 12 * 1024 * 1024


class SourceError(Exception):
    pass


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        old_host = urllib.parse.urlsplit(req.full_url).hostname
        new_host = urllib.parse.urlsplit(newurl).hostname
        if new_host.removeprefix('www.') != old_host.removeprefix('www.'):
            raise SourceError('Cross-host redirect requires source review')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def check_url(url):
    p = urllib.parse.urlsplit(url)
    if p.scheme != 'https' or p.hostname not in ALLOWED_HOSTS or p.username or p.password or p.port not in (None, 443):
        raise SourceError('URL is outside the reviewed public-source allowlist')


def request(url, data=None):
    check_url(url)
    headers = {'User-Agent': USER_AGENT, 'Accept': '*/*'}
    if data is not None:
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.build_opener(SafeRedirect()).open(req, timeout=25) as response:
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise SourceError('Response exceeds 12 MB limit')
            return raw
    except urllib.error.HTTPError as exc:
        raise SourceError('HTTP %s; no access bypass attempted' % exc.code) from exc


def fetch(url, data=None):
    """Honor robots, caching its policy for this process for 24 hours."""
    p = urllib.parse.urlsplit(url)
    check_url(url)
    origin = '%s://%s' % (p.scheme, p.netloc)
    cached = ROBOTS.get(origin)
    if not cached or time.time() - cached[0] > 86400:
        parser = urllib.robotparser.RobotFileParser()
        try:
            text = request(origin + '/robots.txt').decode('utf-8', 'replace')
            parser.parse(text.splitlines())
        except SourceError as exc:
            if 'HTTP 404' not in str(exc):
                raise SourceError('Cannot establish robots policy: ' + str(exc)) from exc
            parser.parse(['User-agent: *', 'Allow: /'])
        ROBOTS[origin] = (time.time(), parser)
    parser = ROBOTS[origin][1]
    if not parser.can_fetch(USER_AGENT, url):
        raise SourceError('Automated access disallowed by robots.txt')
    return request(url, data)


class Node:
    def __init__(self, tag='', attrs=None):
        self.tag, self.attrs, self.children = tag, dict(attrs or []), []

    def text(self):
        if self.tag in ('script', 'style', 'noscript'):
            return ''
        return '\n'.join(c.text() if isinstance(c, Node) else c for c in self.children)

    def walk(self, tag=None):
        for child in self.children:
            if isinstance(child, Node):
                if tag is None or child.tag == tag:
                    yield child
                yield from child.walk(tag)


class Document(HTMLParser):
    VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}

    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = Node()
        self.stack = [self.root]
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(Node(tag, attrs))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                self.stack = self.stack[:i]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def lines(node):
    return [re.sub(r'\s+', ' ', x).strip() for x in node.text().splitlines() if x.strip()]


def money(text):
    match = re.search(r'€\s*([\d][\d.,\s]*\d|\d)', text)
    if not match:
        raise SourceError('No unambiguous EUR asking price found')
    number = re.sub(r'\s', '', match.group(1)).strip('.,')
    if re.fullmatch(r'\d{1,3}([.,]\d{3})+', number):
        number = re.sub(r'[.,]', '', number)
    elif ',' in number and '.' not in number:
        number = number.replace(',', '.')
    value = float(number)
    if not 10000 <= value <= 100000000:
        raise SourceError('Price outside expected property range')
    return value


def field(items, name):
    try:
        return items[items.index(name) + 1]
    except (ValueError, IndexError) as exc:
        raise SourceError('Expected field missing: ' + name) from exc


def parse_unit(html, source):
    items = lines(Document(html).root)
    ref = field(items, 'Property ID')
    items = items[items.index('Property ID'):]
    price = money(field(items, 'Price'))
    size_text = field(items, 'Property Size')
    size = float(re.search(r'[\d.]+', size_text).group())
    beds = int(field(items, 'Bedrooms' if 'Bedrooms' in items else 'Bedroom'))
    if not 10 <= size <= 1000 or not 0 <= beds <= 10 or 'apartment' not in field(items, 'Property Type').lower():
        raise SourceError('Unexpected unit type or dimensions; source needs review')
    return {'id': 'pafilia:' + source['project'].lower().replace(' ', '-') + ':' + ref,
            'reference': ref, 'name': source['name'], 'area': source['area'], 'project': source['project'],
            'price': price, 'size': size, 'bedrooms': beds, 'area_basis': 'developer property size',
            'vat': 'unknown', 'condition': 'developer offer', 'advert_status': field(items, 'Property Status'),
            'source_id': source['id'], 'url': source['url']}


def parse_catalogue(html, source):
    result = []
    for node in Document(html).root.walk('article'):
        title = node.attrs.get('data-track-property')
        if not title:
            continue
        items = lines(node)
        if 'Paphos' not in items:
            continue
        try:
            price_line = next(x for x in items if '€' in x)
            price = money(price_line)
        except (StopIteration, SourceError):
            continue
        result.append({'id': 'pafilia-catalogue:' + node.attrs.get('data-property-id', title),
                       'name': title, 'area': 'Paphos · exact area unverified', 'developer': 'Pafilia',
                       'price': price, 'price_basis': 'starting price, not a specific unit',
                       'vat': 'plus VAT' if 'VAT' in price_line.upper() else 'unknown',
                       'stage': 'Developer marketed · construction stage unverified',
                       'units': None, 'delivery': None, 'url': source['url'], 'source_id': source['id']})
    if not result:
        raise SourceError('No Paphos development cards parsed; layout may have changed')
    return list({item['id']: item for item in result}.values())


def parse_project(html, source):
    items = lines(Document(html).root)
    price_line = field(items, 'Starting from')
    return {'id': source['id'], 'name': source['name'], 'area': source['area'], 'developer': 'Pafilia',
            'price': money(price_line), 'price_basis': 'project starting price; mixed property types',
            'vat': 'plus VAT' if 'VAT' in price_line.upper() else 'unknown',
            'stage': 'Developer new launch · permits unverified', 'units': None, 'delivery': None,
            'url': source['url'], 'source_id': source['id']}


def parse_domenica(html, source):
    """Match explicit available-unit cards to public page pricing data; no JS execution."""
    doc = Document(html)
    items = lines(doc.root)
    # Navigation also contains "Location". Read only the project-details block.
    starts = [i for i, value in enumerate(items[:-1]) if value == 'Status' and items[i+1] in ('Available For Sale', 'Sold Out', 'Reserved')]
    if len(starts) != 1:
        raise SourceError('Unambiguous project-details block not found')
    items = items[starts[0]:starts[0]+30]
    price_line = field(items, 'Price Range')
    lower = re.search(r'€\s*(\d+(?:\.\d+)?)\s*[kK]', price_line)
    price = float(lower.group(1))*1000 if lower else money(price_line)
    status = field(items, 'Status')
    stage = field(items, 'Construction Stage')
    area = field(items, 'Location').replace(', Pafos', '').replace(', Paphos', '')
    if source.get('expected_area') and area.casefold() != source['expected_area'].casefold():
        raise SourceError('Project area changed or was not parsed safely')
    project = {'id': source['id'], 'name': source['project'], 'area': area, 'developer': 'Domenica Group',
               'price': price, 'price_basis': 'lower bound of project price range; not a unit quote',
               'vat': 'unknown', 'stage': 'Developer reports: '+stage+' · approval/progress independently unverified',
               'advert_status': status, 'units': None, 'delivery': None,
               'source_id': source['id'], 'url': source['url']}
    pattern = r'key:("(?:[^"\\]|\\.)*"),description:("(?:[^"\\]|\\.)*")'
    quotes = {}
    for raw_key, raw_description in re.findall(pattern, html):
        key, description = json.loads(raw_key), json.loads(raw_description)
        if '€' in description:
            quotes.setdefault(key, set()).add(money(description))
    units, available = {}, 0
    for card in doc.root.walk('article'):
        key = card.attrs.get('data-unit-key')
        if not key:
            continue
        statuses = [' '.join(lines(n)) for n in card.walk('span') if 'studio-unit-status' in n.attrs.get('class', '')]
        if statuses != ['Available For Sale']:
            continue
        available += 1
        prices = quotes.get(key, set())
        if len(prices) > 1:
            raise SourceError('Conflicting public unit prices for '+key)
        if not prices:
            continue
        text = ' '.join(lines(card))
        size_match = re.search(r'Internal Covered\s+(\d+(?:[.,]\d+)?)\s*m2', text)
        beds_match = re.search(r'(\d+)\s+Bed', text)
        if not size_match or not beds_match:
            continue
        units[key] = {'id': source['id']+':'+key, 'reference': key, 'name': source['project']+' · '+key,
                      'area': area, 'project': source['project'], 'price': next(iter(prices)),
                      'size': float(size_match.group(1).replace(',', '.')), 'bedrooms': int(beds_match.group(1)),
                      'area_basis': 'internal', 'vat': 'unknown', 'condition': 'developer offer',
                      'advert_status': 'Available For Sale', 'source_id': source['id'], 'url': source['url'],
                      'price_basis': 'Public page unit-pricing data; confirm with developer'}
    if available and not units:
        raise SourceError('Available unit cards have no safely matched public unit prices')
    return project, list(units.values())


def cbc(fetcher=fetch):
    url = 'https://www.centralbank.cy/en/publications/residential-property-price-indices'
    doc = Document(fetcher(url).decode('utf-8', 'replace'))
    links = [urllib.parse.urljoin(url, a.attrs.get('href', '')) for a in doc.root.walk('a')
             if re.search(r'Data_RPPI_\d{4}Q[1-4]_EN\.xls$', a.attrs.get('href', ''))]
    if not links:
        raise SourceError('CBC workbook link not found')
    workbook_url = max(links)
    import xlrd
    book = xlrd.open_workbook(file_contents=fetcher(workbook_url))
    sheet = book.sheet_by_index(0)
    # Validate district/type headers before relying on column positions.
    if sheet.cell_value(4, 13) != 'Paphos' or sheet.cell_value(4, 18) != 'Paphos' or sheet.cell_value(3, 10) != 'Flats by district' or sheet.cell_value(3, 15) != 'Houses by district':
        raise SourceError('CBC workbook headers changed')
    year, values = None, []
    for i in range(5, sheet.nrows):
        row = sheet.row_values(i)
        if isinstance(row[0], (float, int)):
            year = int(row[0])
        if year and row[1] in ('Q1', 'Q2', 'Q3', 'Q4') and all(isinstance(row[c], (float, int)) and row[c] > 0 for c in (13, 18)):
            values.append({'period': str(year) + row[1], 'apartments': row[13], 'houses': row[18]})
    if len(values) < 8:
        raise SourceError('CBC history unexpectedly short')
    return {'series': values, 'source_url': workbook_url, 'unit': 'index; 2010Q1 = 100', 'vintage': values[-1]['period']}


def permits(url, fetcher=fetch):
    meta = json.loads(fetcher(url))
    choices = {'DISTRICT': 'Pafos', 'URBAN/RURAL': 'Total', 'MEASUREMENT': 'Number',
               'REFERENCE PERIOD': 'Monthly data', 'NUMBER/AREA/VALUE/DWELLING UNITS': 'Dwelling units'}
    query = []
    months = {}
    for var in meta['variables']:
        code = var['code']
        if code == 'MONTH':
            selected = var['values'][-36:]
            months = dict(zip(var['values'], var['valueTexts']))
        else:
            if code not in choices:
                raise SourceError('Unknown CYSTAT dimension: ' + code)
            selected = [var['values'][var['valueTexts'].index(choices[code])]]
        query.append({'code': code, 'selection': {'filter': 'item', 'values': selected}})
    payload = json.dumps({'query': query, 'response': {'format': 'json'}}).encode()
    response = json.loads(fetcher(url, payload))
    month_column = next(i for i, c in enumerate(response['columns']) if c['code'] == 'MONTH')
    values = []
    for row in response['data']:
        raw = row['values'][0]
        number = float(raw) if re.fullmatch(r'-?\d+(\.\d+)?', raw) else None
        values.append({'period': months.get(row['key'][month_column], row['key'][month_column]), 'value': number})
    if not values:
        raise SourceError('No CYSTAT observations returned')
    return {'series': values, 'source_url': url, 'unit': 'permitted dwelling units; Pafos district; monthly',
            'note': 'Permitted units are potential supply, not completed or available flats.'}


def releases(html, url):
    found = {}
    for a in Document(html).root.walk('a'):
        text = ' '.join(lines(a))
        href = urllib.parse.urljoin(url, a.attrs.get('href', ''))
        if '/statistics/' in href and re.search(r'20\d\d', text) and re.search(r'contract|πωλητ', text, re.I):
            found[href] = {'title': text[:180], 'url': href}
    if not found:
        raise SourceError('Sales-contract publication links not found')
    return {'releases': sorted(found.values(), key=lambda x: x['title'], reverse=True)[:12],
            'note': 'Publication watch only. No district sale prices inferred.'}
