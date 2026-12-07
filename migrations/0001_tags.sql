create table tags (
  id text primary key,
  energy integer check (energy in (1, 2, 3)),
  mood text check (mood in ('warm', 'cold')),
  bassweight integer check (bassweight in (1, 2, 3)),
  free text not null default '[]',
  updated_at integer not null
);
