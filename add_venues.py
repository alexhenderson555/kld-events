import json

with open('venues.json', 'r', encoding='utf-8') as f:
    venues = json.load(f)

venues['Кауп'] = {
    'address': 'Романово',
    'aliases': ['поселение кауп', 'кауп', 'деревня викингов кауп']
}

venues['Сквер у гостиницы Москва'] = {
    'address': 'проспект Мира, 19-21',
    'aliases': ['сквер у гостиницы москва', 'гостиный сквер', 'пр. мира (напротив зоопарка)', 'сквер у гостиницы «москва»', 'проспект мира напротив зоопарка', 'artisone маркет']
}

venues['Калининградский Стендап Клуб'] = {
    'address': 'ул. Горького, 104',
    'aliases': ['калининградский стендап клуб', 'стендап клуб на горького', 'standup club kaliningrad']
}

with open('venues.json', 'w', encoding='utf-8') as f:
    json.dump(venues, f, ensure_ascii=False, indent=2)

print("Added venues to venues.json")
