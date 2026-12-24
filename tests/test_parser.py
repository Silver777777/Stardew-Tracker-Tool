from pathlib import Path
from parser import find_save_files, parse_save

def _make_save_xml(house_level: int = 0) -> str:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<SaveGame xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <player>
    <name>TestFarmer</name>
    <farmName>Test</farmName>
    <houseUpgradeLevel>{house_level}</houseUpgradeLevel>
    <farmingLevel>5</farmingLevel>
    <foragingLevel>2</foragingLevel>
    <professions><int>1</int></professions>
    <money>500</money>
    <totalMoneyEarned>1000</totalMoneyEarned>
  </player>
  <currentSeason>fall</currentSeason>
  <dayOfMonth>10</dayOfMonth>
  <year>1</year>
  <dailyLuck>0.01</dailyLuck>
  <gameVersion>1.6.15</gameVersion>
  <locations>
    <GameLocation xsi:type="Farm">
      <name>Farm</name>
      <terrainFeatures>
        <item>
          <key><Vector2><X>10</X><Y>10</Y></Vector2></key>
          <value><TerrainFeature xsi:type="HoeDirt">
            <state>1</state>
            <crop>
              <indexOfHarvest>282</indexOfHarvest>
              <phaseDays><int>1</int><int>2</int><int>99999</int></phaseDays>
              <currentPhase>0</currentPhase>
              <dayOfCurrentPhase>0</dayOfCurrentPhase>
              <dead>false</dead>
              <forageCrop>false</forageCrop>
            </crop>
          </TerrainFeature></value>
        </item>
        <item>
          <key><Vector2><X>12</X><Y>12</Y></Vector2></key>
          <value><TerrainFeature xsi:type="HoeDirt">
            <state>0</state>
            <crop>
              <forageCrop>true</forageCrop>
              <whichForageCrop>2</whichForageCrop>
              <dead>false</dead>
            </crop>
          </TerrainFeature></value>
        </item>
      </terrainFeatures>
      <objects>
        <item>
          <key><Vector2><X>11</X><Y>10</Y></Vector2></key>
          <value><Object><name>Quality Sprinkler</name></Object></value>
        </item>
        <item>
          <key><Vector2><X>9</X><Y>10</Y></Vector2></key>
          <value><Object><name>Scarecrow</name></Object></value>
        </item>
        <item>
          <key><Vector2><X>10</X><Y>9</Y></Vector2></key>
          <value><Object xsi:type="Chest"><name>Chest</name></Object></value>
        </item>
        <item>
          <key><Vector2><X>8</X><Y>8</Y></Vector2></key>
          <value><Object><name>Dehydrator</name></Object></value>
        </item>
      </objects>
    </GameLocation>
    <GameLocation xsi:type="Cellar">
      <name>Cellar</name>
      <objects>
        <item>
          <key><Vector2><X>1</X><Y>1</Y></Vector2></key>
          <value><Object><name>Cask</name></Object></value>
        </item>
      </objects>
    </GameLocation>
    <GameLocation xsi:type="Cellar">
      <name>Cellar2</name>
      <objects>
        <item>
          <key><Vector2><X>1</X><Y>1</Y></Vector2></key>
          <value><Object><name>Cask</name></Object></value>
        </item>
      </objects>
    </GameLocation>
  </locations>
</SaveGame>
"""

def test_forage_excluded_and_map_objects_parsed(tmp_path: Path):
    save_file = tmp_path / "Test_123456"
    save_file.write_text(_make_save_xml(house_level=0), encoding="utf-8")

    rep = parse_save(save_file)
    assert len(rep.records) == 1
    assert rep.records[0].is_forage is False
    assert (rep.records[0].x, rep.records[0].y) == (10, 10)

    objs = {(x, y, kind) for x, y, kind, _name in rep.map_objects.get("Farm", [])}
    assert (11, 10, "sprinkler") in objs
    assert (9, 10, "scarecrow") in objs
    assert (10, 9, "chest") in objs

def test_cellar_casks_gated_by_house_upgrade_level(tmp_path: Path):
    save_low = tmp_path / "Low_123"
    save_low.write_text(_make_save_xml(house_level=2), encoding="utf-8")
    rep_low = parse_save(save_low)
    assert rep_low.artisan_machines.get("Cask", 0) == 0
    assert rep_low.artisan_machines.get("Dehydrator", 0) == 1

    save_high = tmp_path / "High_123"
    save_high.write_text(_make_save_xml(house_level=3), encoding="utf-8")
    rep_high = parse_save(save_high)
    # Only Cellar (1 cask), Cellar2 must be ignored
    assert rep_high.artisan_machines.get("Cask", 0) == 1

def test_real_save_smoke_if_present():
    saves = find_save_files()
    if not saves:
        return
    rep = parse_save(saves[0])
    assert rep.year >= 1
    assert all(not r.is_forage for r in rep.records)
