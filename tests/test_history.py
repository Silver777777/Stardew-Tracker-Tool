from pathlib import Path
from history import HistoryStore
from parser import parse_save

def _save(tmp_path: Path, name: str, day: int, watered: int = 1) -> Path:
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
<SaveGame xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <player><name>T</name><farmName>F</farmName><houseUpgradeLevel>0</houseUpgradeLevel></player>
  <currentSeason>fall</currentSeason>
  <dayOfMonth>{day}</dayOfMonth>
  <year>1</year>
  <gameVersion>1.6.15</gameVersion>
  <locations>
    <GameLocation xsi:type="Farm">
      <name>Farm</name>
      <terrainFeatures>
        <item>
          <key><Vector2><X>5</X><Y>5</Y></Vector2></key>
          <value><TerrainFeature xsi:type="HoeDirt">
            <state>{watered}</state>
            <crop>
              <indexOfHarvest>282</indexOfHarvest>
              <phaseDays><int>1</int><int>99999</int></phaseDays>
              <currentPhase>0</currentPhase>
              <dayOfCurrentPhase>0</dayOfCurrentPhase>
              <dead>false</dead>
              <forageCrop>false</forageCrop>
            </crop>
          </TerrainFeature></value>
        </item>
      </terrainFeatures>
    </GameLocation>
  </locations>
</SaveGame>
"""
    p = tmp_path / name
    p.write_text(xml, encoding="utf-8")
    return p

def test_history_save_list_and_delete(tmp_path: Path):
    db_path = tmp_path / "test_history.db"
    store = HistoryStore(db_path=db_path)

    r1 = parse_save(_save(tmp_path, "TestFarm_999", day=1, watered=1))
    r2 = parse_save(_save(tmp_path, "TestFarm_999", day=2, watered=0))

    id1 = store.record_report(r1)
    id2 = store.record_report(r2)
    assert id1 != id2

    save_key = store.save_key_for_path(r1.save_path)
    snaps = store.get_snapshots(save_key)
    assert len(snaps) == 2

    store.delete_snapshot(id1)
    snaps_after = store.get_snapshots(save_key)
    assert len(snaps_after) == 1
