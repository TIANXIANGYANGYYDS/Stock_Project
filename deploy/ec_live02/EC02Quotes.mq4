// Dedicated MT4 market-data export. No trade functions, DLLs, HTTP or account identifiers.
#property strict
#property version "1.20"
#define TARGET "XAUUSD"
#define SERVER "ECMarkets-Live02"
#define DIR "EC02\\"
int frames[8]={1,5,15,30,60,240,1440,10080};
int maxRows[8]={1150000,230000,78000,40000,45000,18000,12000,4000};
datetime latest[8],oldest[8];
int offset[8], attempts[8];
int tickFile=INVALID_HANDLE,owner=INVALID_HANDLE;
long currentDay=-1;
uint pulse=0, roundNo=0;
bool synced=false;

bool connected(){
   return !IsTesting() && !IsOptimization() && IsConnected() && AccountServer()==SERVER &&
          AccountInfoInteger(ACCOUNT_TRADE_MODE)==ACCOUNT_TRADE_MODE_REAL;
}
bool correct(){
   return connected() && !AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) &&
          !TerminalInfoInteger(TERMINAL_TRADE_ALLOWED);
}
long cents(const double p){return (long)MathRound(p*100.0);}
int appendFile(const string name){
   int f=FileOpen(DIR+name+".csv",FILE_CSV|FILE_ANSI|FILE_READ|FILE_WRITE|FILE_SHARE_READ,',');
   if(f!=INVALID_HANDLE && !FileSeek(f,0,SEEK_END)){FileClose(f);return INVALID_HANDLE;}
   return f;
}
void heartbeat(const int state){
   int f=FileOpen(DIR+"status.csv",FILE_CSV|FILE_ANSI|FILE_WRITE|FILE_SHARE_READ,',');
   if(f==INVALID_HANDLE) return;
   FileWrite(f,SERVER,TARGET,state,(long)TimeGMT(),(long)TimeCurrent());
   FileClose(f);
}
void eventCode(int state){
   int f=appendFile("events");
   if(f==INVALID_HANDLE) return;
   FileWrite(f,(long)TimeGMT(),state);
   FileClose(f);
}
int OnInit(){
   if(IsTesting() || IsOptimization()) return INIT_FAILED;
   FolderCreate("EC02");
   owner=INVALID_HANDLE;
   pulse=0;
   ArrayInitialize(offset,0); ArrayInitialize(attempts,0);
   ArrayInitialize(latest,0); ArrayInitialize(oldest,0);
   if(!EventSetTimer(1)){eventCode(12);return INIT_FAILED;}
   eventCode(10);
   return INIT_SUCCEEDED;
}
void OnDeinit(const int reason){
   eventCode(20+reason);
   EventKillTimer();
   if(tickFile!=INVALID_HANDLE) FileClose(tickFile);
   if(owner!=INVALID_HANDLE){heartbeat(0);FileClose(owner);}
}
void OnTick(){
   if(owner==INVALID_HANDLE || !correct() || Symbol()!=TARGET || Period()!=PERIOD_M1 || Digits!=2) return;
   MqlTick q;
   if(!SymbolInfoTick(TARGET,q) || q.bid<=0 || q.ask<q.bid || q.time<=0) return;
   long day=(long)q.time/86400;
   if(tickFile==INVALID_HANDLE || currentDay!=day){
      if(tickFile!=INVALID_HANDLE) FileClose(tickFile);
      tickFile=appendFile("T-"+IntegerToString(day));
      currentDay=day;
   }
   if(tickFile==INVALID_HANDLE) return;
   if(FileWrite(tickFile,SERVER,TARGET,(long)q.time,cents(q.bid),cents(q.ask),
                (long)TimeGMT(),(long)GetTickCount())==0){
      FileClose(tickFile);tickFile=INVALID_HANDLE;
   }
}
bool exportRates(const int tf,const int shift,const int count,datetime &first,datetime &last){
   MqlRates a[];
   int n=CopyRates(TARGET,(ENUM_TIMEFRAMES)tf,shift,count,a);
   if(n<=0 || !correct()) return false;
   int f=appendFile("B-"+IntegerToString((long)TimeGMT()/86400));
   if(f==INVALID_HANDLE) return false;
   bool ok=true;
   for(int j=0;j<n;j++){
      if(FileWrite(f,SERVER,TARGET,tf,(long)a[j].time,cents(a[j].open),cents(a[j].high),
                   cents(a[j].low),cents(a[j].close),a[j].tick_volume)==0){ok=false;break;}
   }
   FileClose(f);
   if(ok){first=a[0].time;last=a[n-1].time;}
   return ok;
}
void update(const int k){
   int tf=frames[k];
   datetime closed=iTime(TARGET,tf,1);
   if(closed<=0 || closed==latest[k]) return;
   int start=latest[k]==0 ? 0 : iBarShift(TARGET,tf,latest[k],true);
   int count=start>1 ? MathMin(start,512) : 2;
   datetime f=0,l=0;
   if(exportRates(tf,1,count,f,l)){
      if(latest[k]==0 || start<0 || start>512){offset[k]=0;oldest[k]=0;}
      latest[k]=l;
   }
}
void backfill(const int k){
   int tf=frames[k];
   int bars=(int)SeriesInfoInteger(TARGET,(ENUM_TIMEFRAMES)tf,SERIES_BARS_COUNT);
   datetime first=(datetime)SeriesInfoInteger(TARGET,(ENUM_TIMEFRAMES)tf,SERIES_SERVER_FIRSTDATE);
   datetime local=(datetime)SeriesInfoInteger(TARGET,(ENUM_TIMEFRAMES)tf,SERIES_FIRSTDATE);
   if(first>0 && local>first && attempts[k]<200 && bars<maxRows[k]){
      // Probe just inside this broker's own history. Never use History Center.
      datetime probe[];
      CopyTime(TARGET,(ENUM_TIMEFRAMES)tf,first,(datetime)(first+86400*4),probe);
      attempts[k]++;
      if(attempts[k]>=2){
         long id=ChartFirst();
         while(id>=0 && (ChartSymbol(id)!=TARGET || ChartPeriod(id)!=tf)) id=ChartNext(id);
         if(id<0 && attempts[k]==2) id=ChartOpen(TARGET,(ENUM_TIMEFRAMES)tf);
         if(id>=0){
            ChartSetInteger(id,CHART_AUTOSCROLL,false);
            ChartSetInteger(id,CHART_SCALE,0);
            ChartNavigate(id,CHART_BEGIN,-2048);
         }
      }
   }
   if(oldest[k]>0){
      int ix=iBarShift(TARGET,tf,oldest[k],true);
      if(ix>=1) offset[k]=ix;
   }
   int shift=offset[k]+1;
   if(shift>maxRows[k]) return;
   if(bars<=shift){
      if(first>0 && local<=first) return;
      if(local>first && first>0 && (attempts[k]<200 || roundNo%119==0)){
         datetime f=0,l=0;
         if(exportRates(tf,shift,MathMin(2048,maxRows[k]-shift+1),f,l)) oldest[k]=f;
      }
      return;
   }
   int n=MathMin(2048,MathMin(bars-shift,maxRows[k]-shift+1));
   datetime f=0,l=0;
   if(exportRates(tf,shift,n,f,l)){
      oldest[k]=f;
      offset[k]=shift+n-1;
   }
}
void OnTimer(){
   if(tickFile!=INVALID_HANDLE) FileFlush(tickFile);
   pulse++;
   if(pulse==1) eventCode(30);
   if(owner==INVALID_HANDLE){
      // Elect a single collector only after the chart actually receives timers.
      owner=FileOpen(DIR+"owner.lck",FILE_BIN|FILE_READ|FILE_WRITE);
      if(owner==INVALID_HANDLE) return;
      eventCode(40);
   }
   if(!correct()){
      if(pulse%3==1) heartbeat(connected()?3:0);
      return;
   }
   if(Symbol()!=TARGET || Period()!=PERIOD_M1){
      if(pulse%3==1){
         heartbeat(1);
         if(SymbolSelect(TARGET,true)) ChartSetSymbolPeriod(0,TARGET,PERIOD_M1);
      }
      return;
   }
   if(Digits!=2){if(pulse%3==1) heartbeat(1);return;}
   RefreshRates();
   if(pulse%3==1){
      heartbeat(2);
      int fd=FileOpen(DIR+"checks.csv",FILE_CSV|FILE_ANSI|FILE_WRITE|FILE_SHARE_READ,',');
      if(fd!=INVALID_HANDLE){
         FileWrite(fd,(long)TimeGMT(),(int)AccountInfoInteger(ACCOUNT_TRADE_ALLOWED),
                   (int)TerminalInfoInteger(TERMINAL_TRADE_ALLOWED),TerminalInfoInteger(TERMINAL_MAXBARS));
         for(int j=0;j<8;j++){
            int tf=frames[j];
            FileWrite(fd,tf,SeriesInfoInteger(TARGET,(ENUM_TIMEFRAMES)tf,SERIES_BARS_COUNT),SeriesInfoInteger(TARGET,(ENUM_TIMEFRAMES)tf,SERIES_SERVER_FIRSTDATE),
                      SeriesInfoInteger(TARGET,(ENUM_TIMEFRAMES)tf,SERIES_FIRSTDATE));
         }
         FileClose(fd);
      }
   }
   if(!synced){ArrayInitialize(offset,0);ArrayInitialize(oldest,0);ArrayInitialize(latest,0);synced=true;}
   for(int k=0;k<8;k++) update(k);
   int slot=(int)(roundNo%8);
   backfill(slot);
   if(slot!=0 && roundNo<240 && attempts[0]<200) backfill(0);
   if(slot!=1 && roundNo<120) backfill(1);
   roundNo++;
}
