import React from "react";
import { Link } from "react-router";
import { publicApi } from "../app/publicApi.js";
import "../app/public.css";

// The first screen (after the login, see RequireLogin): what the robot does and two paths - the showcase and the product.
export function Start() {
  const [signedIn, setSignedIn] = React.useState(false);
  React.useEffect(() => {
    let live = true;
    publicApi.me().then(() => live && setSignedIn(true), () => {});
    return () => { live = false; };
  }, []);
  return <main className="start">
    <div className="start-inner">
      <h1 className="start-title">Робот маркетплейсов ПО</h1>
      <p className="start-lead">
        Каждый час собирает закупки программного обеспечения с площадок, проверяет их по пяти критериям,
        подбирает позиции из каталога магазина и готовит коммерческое предложение с ценами и НДС.
      </p>
      <div className="start-paths">
        <Link className="start-path" to="/ideal">
          <span className="start-path-title">Идеальные заявки</span>
          <span className="start-path-text">
            Прошедшие закупки, которые жюри назвало идеальными, пройденные роботом от карточки до готового КП.
          </span>
          <span className="start-path-foot">Только просмотр</span>
        </Link>
        <Link className="start-path start-path-main" to={signedIn ? "/deals" : "/login"}>
          <span className="start-path-title">Рабочий продукт</span>
          <span className="start-path-text">
            Живые сделки со всех площадок: критерии с цитатами, подбор позиций, правка цен, сборка КП, Excel и рассылка.
          </span>
          <span className="start-path-foot">{signedIn ? "Вы уже вошли: открыть сделки" : "Вход по логину и паролю"}</span>
        </Link>
      </div>
    </div>
  </main>;
}
